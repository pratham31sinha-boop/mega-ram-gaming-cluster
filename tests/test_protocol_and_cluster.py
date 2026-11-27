"""Unit & integration tests for MEGA RAM protocol, coordinator, nodes, and NBD server."""

from __future__ import annotations

import os
import socket
import struct
import tempfile
import time
import unittest

from megaram.coordinator import MemoryCoordinator
from megaram.http_node import HttpMemoryNodeServer
from megaram.nbd_server import (
    NBD_CMD_DISC,
    NBD_CMD_FLUSH,
    NBD_CMD_READ,
    NBD_CMD_TRIM,
    NBD_CMD_WRITE,
    NBD_FLAG_FIXED_NEWSTYLE,
    NBD_FLAG_NO_ZEROES,
    NBD_IHAVEOPT,
    NBD_MAGIC,
    NBD_OPT_GO,
    NBD_REP_ACK,
    NBD_REP_MAGIC,
    NBD_REQUEST_MAGIC,
    NBD_SIMPLE_REPLY_MAGIC,
    DistributedNBDServer,
)
from megaram.node import MemoryNodeServer
from megaram.protocol import OpCode, ProtocolError, decode_frame, encode_frame, recv_exact


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestProtocolAndCluster(unittest.TestCase):
    def test_hmac_auth_and_crc_verification(self) -> None:
        secret = b"test-cluster-secret-key"
        raw = encode_frame(OpCode.PING, 42, b"hello", secret=secret)
        s1, s2 = socket.socketpair()
        try:
            s1.sendall(raw)
            frame = decode_frame(s2, secret=secret)
            self.assertEqual(frame.opcode, OpCode.PING)
            self.assertEqual(frame.seq, 42)
            self.assertEqual(frame.payload, b"hello")

            # Wrong secret must fail HMAC check
            s1.sendall(raw)
            with self.assertRaises(ProtocolError):
                decode_frame(s2, secret=b"wrong-secret")

            # Corrupted byte in payload must fail CRC32 check
            tampered = bytearray(raw)
            tampered[-1] ^= 0xFF
            s1.sendall(bytes(tampered))
            with self.assertRaises(ProtocolError):
                decode_frame(s2, secret=secret)
        finally:
            s1.close()
            s2.close()

    def test_multi_node_registration_striping_and_tmpfs_backing(self) -> None:
        secret = b"mega-ram-secret"
        coord = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, heartbeat_timeout_s=4.0, secret=secret)
        coord.start()
        nodes = []
        try:
            for idx in range(3):
                n = MemoryNodeServer(
                    node_id=f"node-{idx+1}",
                    listen_host="127.0.0.1",
                    listen_port=0,
                    coordinator_host="127.0.0.1",
                    coordinator_port=coord.bound_port,
                    capacity_bytes=8 * 1024 * 1024,
                    heartbeat_interval_s=0.5,
                    secret=secret,
                    backing="tmpfs" if idx == 0 else "ram",
                    simulated=True,
                )
                n.start()
                nodes.append(n)

            time.sleep(0.2)
            snap = coord.status_snapshot()
            self.assertEqual(snap["nodes_online"], 3)

            # Write 12 distinct 64 KiB pages; confirm they stripe across nodes
            page_size = 65536
            for pid in range(12):
                payload = bytes([(pid * 17) & 0xFF]) * page_size
                coord.put_page(pid, payload)

            snap_after = coord.status_snapshot()
            self.assertEqual(snap_after["pages_tracked"], 12)
            stored_counts = [n["pages_stored"] for n in snap_after["nodes"]]
            self.assertTrue(all(c > 0 for c in stored_counts), f"Expected striping across all nodes, got {stored_counts}")

            for pid in range(12):
                got = coord.get_page(pid)
                self.assertEqual(got, bytes([(pid * 17) & 0xFF]) * page_size)
        finally:
            for n in nodes:
                n.stop(drain=False)
            coord.stop()

    def test_graceful_drain_migrates_pages_to_surviving_nodes(self) -> None:
        coord = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, heartbeat_timeout_s=4.0)
        coord.start()
        nodes = []
        try:
            for idx in range(3):
                n = MemoryNodeServer(
                    node_id=f"n-{idx+1}",
                    listen_host="127.0.0.1",
                    listen_port=0,
                    coordinator_host="127.0.0.1",
                    coordinator_port=coord.bound_port,
                    capacity_bytes=8 * 1024 * 1024,
                    heartbeat_interval_s=0.5,
                )
                n.start()
                nodes.append(n)

            for pid in range(15):
                coord.put_page(pid, f"page-{pid}".encode("utf-8").ljust(4096, b"\x00"))

            # Gracefully stop node 0 (triggers DRAIN_REQUEST)
            nodes[0].stop(drain=True)
            snap = coord.status_snapshot()
            self.assertEqual(snap["nodes_online"], 2)
            self.assertEqual(snap["telemetry"]["lost_pages"], 0)
            self.assertGreater(snap["telemetry"]["migrations"], 0)

            # Coordinator-triggered drain keeps node OFFLINE and instructs it to disconnect
            res_drain = coord.drain_node("n-2")
            self.assertEqual(res_drain["status"], "drained")
            time.sleep(0.8)
            self.assertEqual(coord.status_snapshot()["nodes_online"], 1)

            for pid in range(15):
                got = coord.get_page(pid)
                self.assertTrue(got.startswith(f"page-{pid}".encode("utf-8")))
        finally:
            for n in nodes[1:]:
                n.stop(drain=False)
            coord.stop()

    def test_abrupt_node_kill_replica_recovery_and_unreplicated_failure(self) -> None:
        # 1. With replica_factor=2, abrupt kill recovers seamlessly
        coord_rep = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, heartbeat_timeout_s=1.2, replica_factor=2)
        coord_rep.start()
        n1 = MemoryNodeServer("r1", "127.0.0.1", 0, coordinator_port=coord_rep.bound_port, capacity_bytes=4 * 1024 * 1024, heartbeat_interval_s=0.3)
        n2 = MemoryNodeServer("r2", "127.0.0.1", 0, coordinator_port=coord_rep.bound_port, capacity_bytes=4 * 1024 * 1024, heartbeat_interval_s=0.3)
        try:
            n1.start()
            n2.start()
            coord_rep.put_page(100, b"X" * 4096)
            # Abruptly kill n1 without draining
            n1.stop(drain=False)
            time.sleep(1.6)
            # Coordinator must still serve page 100 from replica r2
            self.assertEqual(coord_rep.get_page(100), b"X" * 4096)
            self.assertEqual(coord_rep.status_snapshot()["telemetry"]["lost_pages"], 0)
        finally:
            n2.stop(drain=False)
            coord_rep.stop()

        # 2. With replica_factor=1 and no spill dir, abrupt node loss reports missing/unreachable page cleanly
        coord_single = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, heartbeat_timeout_s=0.6, replica_factor=1)
        coord_single.start()
        s1 = MemoryNodeServer("s1", "127.0.0.1", 0, coordinator_port=coord_single.bound_port, capacity_bytes=4 * 1024 * 1024, heartbeat_interval_s=0.2)
        try:
            s1.start()
            coord_single.put_page(200, b"Y" * 4096)
            s1.stop(drain=False)
            time.sleep(1.8)
            with self.assertRaises((KeyError, ConnectionError)):
                coord_single.get_page(200)
            self.assertGreaterEqual(coord_single.status_snapshot()["telemetry"]["lost_pages"], 1)
        finally:
            coord_single.stop()

    def test_nbd_newstyle_handshake_write_read_trim_disc(self) -> None:
        coord = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0)
        coord.start()
        node = MemoryNodeServer("nbd-n1", "127.0.0.1", 0, coordinator_port=coord.bound_port, capacity_bytes=8 * 1024 * 1024)
        node.start()
        nbd = DistributedNBDServer(coord, listen_host="127.0.0.1", listen_port=0, export_name="megaram0", export_size_bytes=4 * 1024 * 1024, page_size=4096)
        nbd.start()
        try:
            with socket.create_connection(("127.0.0.1", nbd.bound_port), timeout=5) as sock:
                magic, ihave, hs_flags = struct.unpack("!QQH", recv_exact(sock, 18))
                self.assertEqual(magic, NBD_MAGIC)
                self.assertEqual(ihave, NBD_IHAVEOPT)
                sock.sendall(struct.pack("!I", NBD_FLAG_FIXED_NEWSTYLE | NBD_FLAG_NO_ZEROES))

                # Send NBD_OPT_GO for "megaram0"
                exp_b = b"megaram0"
                opt_payload = struct.pack("!I", len(exp_b)) + exp_b + struct.pack("!H", 0)
                sock.sendall(struct.pack("!QII", NBD_IHAVEOPT, NBD_OPT_GO, len(opt_payload)) + opt_payload)

                got_ack = False
                while not got_ack:
                    rmagic, ropt, rtype, rlen = struct.unpack("!QIII", recv_exact(sock, 20))
                    self.assertEqual(rmagic, NBD_REP_MAGIC)
                    self.assertEqual(ropt, NBD_OPT_GO)
                    if rlen:
                        recv_exact(sock, rlen)
                    if rtype == NBD_REP_ACK:
                        got_ack = True

                # Write unaligned 5000 bytes spanning two 4K pages
                test_bytes = os.urandom(5000)
                sock.sendall(struct.pack("!IHHQQI", NBD_REQUEST_MAGIC, 0, NBD_CMD_WRITE, 1, 1024, len(test_bytes)) + test_bytes)
                rmagic, err, handle = struct.unpack("!IIQ", recv_exact(sock, 16))
                self.assertEqual((rmagic, err, handle), (NBD_SIMPLE_REPLY_MAGIC, 0, 1))

                # Flush
                sock.sendall(struct.pack("!IHHQQI", NBD_REQUEST_MAGIC, 0, NBD_CMD_FLUSH, 2, 0, 0))
                rmagic, err, handle = struct.unpack("!IIQ", recv_exact(sock, 16))
                self.assertEqual((rmagic, err, handle), (NBD_SIMPLE_REPLY_MAGIC, 0, 2))

                # Read back
                sock.sendall(struct.pack("!IHHQQI", NBD_REQUEST_MAGIC, 0, NBD_CMD_READ, 3, 1024, len(test_bytes)))
                rmagic, err, handle = struct.unpack("!IIQ", recv_exact(sock, 16))
                self.assertEqual((rmagic, err, handle), (NBD_SIMPLE_REPLY_MAGIC, 0, 3))
                got_bytes = recv_exact(sock, len(test_bytes))
                self.assertEqual(got_bytes, test_bytes)

                # Trim & Disconnect
                sock.sendall(struct.pack("!IHHQQI", NBD_REQUEST_MAGIC, 0, NBD_CMD_TRIM, 4, 0, 8192))
                rmagic, err, handle = struct.unpack("!IIQ", recv_exact(sock, 16))
                self.assertEqual((rmagic, err, handle), (NBD_SIMPLE_REPLY_MAGIC, 0, 4))
                sock.sendall(struct.pack("!IHHQQI", NBD_REQUEST_MAGIC, 0, NBD_CMD_DISC, 5, 0, 0))
        finally:
            nbd.stop()
            node.stop(drain=False)
            coord.stop()

    def test_http_supporter_nodes_registration_and_roundtrip(self) -> None:
        coord = MemoryCoordinator(listen_host="127.0.0.1", listen_port=0, heartbeat_timeout_s=5.0, secret=b"http-sec")
        coord.start()
        h1 = HttpMemoryNodeServer("http-1", "127.0.0.1", 0, capacity_bytes=4 * 1024 * 1024, auth_token="http-sec")
        h2 = HttpMemoryNodeServer("http-2", "127.0.0.1", 0, capacity_bytes=4 * 1024 * 1024, auth_token="http-sec")
        h1.start()
        h2.start()
        try:
            coord.register_node({
                "node_id": "http-1",
                "host": "127.0.0.1",
                "port": h1.bound_port,
                "transport": "http",
                "capacity_bytes": 4 * 1024 * 1024,
            })
            coord.register_node({
                "node_id": "http-2",
                "host": "127.0.0.1",
                "port": h2.bound_port,
                "transport": "http",
                "capacity_bytes": 4 * 1024 * 1024,
            })
            for pid in range(6):
                coord.put_page(5000 + pid, bytes([(pid + 1) * 11]) * 16384)
            for pid in range(6):
                self.assertEqual(coord.get_page(5000 + pid), bytes([(pid + 1) * 11]) * 16384)
            snap = coord.status_snapshot()
            self.assertEqual(snap["nodes_online"], 2)
            self.assertEqual(snap["pages_tracked"], 6)
            # Drain http-1 into http-2 over HTTP
            res = coord.drain_node("http-1")
            self.assertEqual(res["status"], "drained")
            self.assertEqual(res["failed"], 0)
            for pid in range(6):
                self.assertEqual(coord.get_page(5000 + pid), bytes([(pid + 1) * 11]) * 16384)
        finally:
            h1.stop()
            h2.stop()
            coord.stop()


if __name__ == "__main__":
    unittest.main()
