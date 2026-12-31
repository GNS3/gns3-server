#!/usr/bin/env python
#
# Copyright (C) 2017 GNS3 Technologies Inc.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import asyncio
import socket

import pytest
import telnetlib3

from gns3server.utils.asyncio.embed_shell import EmbedShell, EmbedShellServer


class Application(EmbedShell):
    error_types = (ValueError,)

    async def hello(self, name="world"):
        """
        Say hello

        The hello usage
        """
        return f"Hello {name}\n"

    async def show_thing(self, name="x"):
        """
        Show a thing
        """
        return f"thing {name}\n"

    async def refused(self):
        """
        Always refuses
        """
        raise ValueError("not possible")

    async def broken(self):
        """
        Always fails
        """
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_execute():
    shell = Application()

    help_text = await shell.execute("help")
    assert "hello" in help_text and "Say hello" in help_text
    assert "exit" in help_text
    assert await shell.execute("hello") == "Hello world\n"
    assert await shell.execute("hello 'big world'") == "Hello big world\n"
    assert await shell.execute("") == ""
    assert "Unknown command 'nope'" in await shell.execute("nope")
    assert await shell.execute("hello a b") == "Usage: hello [name]\n"
    assert await shell.execute("show thing") == "thing x\n"
    assert await shell.execute("show thing y") == "thing y\n"
    assert "show thing  Show a thing" in help_text
    assert "Unknown command 'show'" in await shell.execute("show")
    assert await shell.execute("show thing a b") == "Usage: show thing [name]\n"
    assert await shell.execute("refused") == "not possible\n"
    assert await shell.execute("broken") == "The command failed\n"


@pytest.mark.asyncio
async def test_telnet_session():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    server = EmbedShellServer(Application(welcome_message="Welcome\n"))
    await server.start("127.0.0.1", port)
    try:
        assert server.running
        reader, writer = await telnetlib3.open_connection("127.0.0.1", port, connect_minwait=0.1, shell=None)
        assert b"Welcome" in await asyncio.wait_for(reader.readuntil(b"Welcome"), timeout=5)
        writer.write("hello gns3\r")
        assert b"Hello gns3" in await asyncio.wait_for(reader.readuntil(b"Hello gns3"), timeout=5)
        # exit closes the connection
        writer.write("exit\r")
        await asyncio.wait_for(reader.read(-1), timeout=5)
        writer.close()

        # a second server cannot take the same port
        with pytest.raises(OSError):
            await EmbedShellServer(Application()).start("127.0.0.1", port)
    finally:
        await server.stop()
    assert not server.running


@pytest.mark.asyncio
async def test_two_shells_at_once():
    # The shells of two nodes (or two clients) must not disturb each other
    servers, clients = [], []
    try:
        for _ in range(2):
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            server = EmbedShellServer(Application(welcome_message="Welcome\n"))
            await server.start("127.0.0.1", port)
            servers.append(server)
            reader, writer = await telnetlib3.open_connection("127.0.0.1", port, connect_minwait=0.1, shell=None)
            await asyncio.wait_for(reader.readuntil(b"Welcome"), timeout=5)
            clients.append((reader, writer))

        # the first client still works after the second one connected
        for index, (reader, writer) in enumerate(clients):
            expected = f"Hello c{index}".encode()
            writer.write(f"hello c{index}\r")
            assert expected in await asyncio.wait_for(reader.readuntil(expected), timeout=5)
    finally:
        for _, writer in clients:
            writer.close()
        for server in servers:
            await server.stop()


@pytest.mark.asyncio
async def test_shell_leaves_sigint_to_the_server():
    # prompt-toolkit takes over SIGINT while a prompt is shown unless told not to: Ctrl-C could no longer stop the server
    import signal

    before = signal.getsignal(signal.SIGINT)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = EmbedShellServer(Application(welcome_message="Welcome\n"))
    await server.start("127.0.0.1", port)
    try:
        reader, writer = await telnetlib3.open_connection("127.0.0.1", port, connect_minwait=0.1, shell=None)
        await asyncio.wait_for(reader.readuntil(b"Welcome"), timeout=5)
        await asyncio.sleep(0.3)  # the prompt is running
        assert signal.getsignal(signal.SIGINT) is before
        writer.close()
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_question_mark_lists_the_commands():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = EmbedShellServer(Application(welcome_message="Welcome\n"))
    await server.start("127.0.0.1", port)
    try:
        reader, writer = await telnetlib3.open_connection("127.0.0.1", port, connect_minwait=0.1, shell=None)
        await asyncio.wait_for(reader.readuntil(b"Welcome"), timeout=5)
        writer.write("?")  # no Enter: the help is shown at once
        assert b"Say hello" in await asyncio.wait_for(reader.readuntil(b"Say hello"), timeout=5)
        # the ? is not part of the line, which can still be completed and run
        writer.write("hello gns3\r")
        assert b"Hello gns3" in await asyncio.wait_for(reader.readuntil(b"Hello gns3"), timeout=5)
        writer.close()
    finally:
        await server.stop()
