import socket

from cs2_coach.cli import dual_stack_sockets


def test_dual_stack_sockets_serve_both_families_on_one_port():
    sockets = dual_stack_sockets(0)
    try:
        ipv4, ipv6 = sockets
        port = ipv4.getsockname()[1]
        assert ipv4.family == socket.AF_INET and ipv6.family == socket.AF_INET6
        assert ipv6.getsockname()[1] == port
        # v6only 让两个 socket 不抢同一个端口，也不依赖内核 bindv6only 设置
        assert ipv6.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            client = socket.socket(family, socket.SOCK_STREAM)
            client.settimeout(2)
            client.connect((host, port))
            client.close()
    finally:
        for sock in sockets:
            sock.close()


def test_dual_stack_sockets_report_the_bound_port():
    first = dual_stack_sockets(0)
    second = dual_stack_sockets(0)
    try:
        assert first[0].getsockname()[1] != second[0].getsockname()[1]
        assert first[0].getsockname()[1] == first[1].getsockname()[1]
        assert second[0].getsockname()[1] == second[1].getsockname()[1]
    finally:
        for sock in first + second:
            sock.close()
