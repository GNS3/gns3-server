#!/usr/bin/env python
#
# Copyright (C) 2015 GNS3 Technologies Inc.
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

"""
A small command shell served over telnet, for devices that have no real
console of their own (for example the Ethernet switch).

Commands are the public coroutine methods of an :class:`EmbedShell` subclass.
Underscores in the name make several words, ``show_mac`` is the command ``show mac``.
The :func:`shell_command` decorator gives a name that cannot be written as a method name.
The first line of a method's docstring is its help text. The telnet protocol is
handled by :class:`AsyncioTelnetServer`, like the consoles of the other nodes.
Editing, history and tab completion come from prompt-toolkit, and every client
has its own independent session.
"""

import asyncio
import contextlib
import copy
import inspect
import logging
import shlex

from prompt_toolkit import PromptSession
from prompt_toolkit.application import create_app_session, run_in_terminal
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.data_structures import Size
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.shortcuts import CompleteStyle

from gns3server.utils.asyncio.telnet_server import AsyncioTelnetServer, TelnetConnection

log = logging.getLogger(__name__)


def shell_command(name=None, modes=None):
    """
    Decorator of a command.

    :param name: the name of the command when it cannot be written as a method name, for example
                 ``show spanning-tree``
    :param modes: the modes of the shell the command exists in, in all of them by default
    """

    def decorator(function):
        if name is not None:
            function.command_name = name
        if modes is not None:
            function.command_modes = tuple(modes)
        return function

    return decorator


class EmbedShell:
    """
    Base class of an embedded shell.

    :param welcome_message: text shown when a client connects
    :param prompt: prompt shown before every command

    A shell may have modes, like the user and configuration modes of a switch. The mode of the shell is ``mode``, and
    a command given the ``modes`` it exists in is only offered there. The state of a client, such as its mode, is kept
    by its own copy of the shell, see :meth:`session`.
    """

    # Public methods of this class that are not commands
    _NOT_COMMANDS = {"run", "execute", "commands"}

    # Exceptions a command raises on purpose, their message is shown to the user
    error_types: tuple[type[Exception], ...] = ()

    # What ? says of a word that starts several commands, for example {"show": "Show information"}
    group_help: dict[str, str] = {}

    def __init__(self, welcome_message=None, prompt="> "):
        self._welcome_message = welcome_message
        self._prompt = prompt
        self.mode = None

    def session(self):
        """
        :returns: the shell of a new client, which keeps the state of that client only
        """

        return copy.copy(self)

    def prompt(self):
        """
        :returns: the text shown before a command
        """

        return self._prompt

    def exit_mode(self):
        """
        Called for ``exit``, a shell with modes goes back one level here.

        :returns: True if the console must be closed
        """

        return True

    def exit_help(self):
        return "Close the console"

    def commands(self):
        """
        :returns: dictionary of command name -> coroutine function
        """

        commands = {}
        for name, value in inspect.getmembers(self, predicate=inspect.iscoroutinefunction):
            modes = getattr(value, "command_modes", None)
            if not name.startswith("_") and name not in self._NOT_COMMANDS and (modes is None or self.mode in modes):
                commands[getattr(value, "command_name", name.replace("_", " "))] = value
        return commands

    def completions(self):
        """
        :returns: the command lines Tab offers
        """

        return sorted([*self.commands(), "exit"])

    def context_help(self, text):
        """
        What the ``?`` key shows: the words that can follow what has been typed, in the current mode, each with what it
        does. ``?`` after a space lists the next words, and after the start of a word the words that begin so.

        :param text: what the user has typed before the ``?``
        :returns: the text to show
        """

        commands = self.commands()
        words = text.split()
        partial = "" if not text or text[-1].isspace() else words.pop()
        entries = {}
        for phrase in self.completions():
            parts = phrase.split()
            if parts[: len(words)] != words or len(parts) <= len(words) or not parts[len(words)].startswith(partial):
                continue
            word = parts[len(words)]
            description = ""
            if len(parts) == len(words) + 1:
                command = commands.get(phrase)
                if command is not None:
                    description = (inspect.getdoc(command) or "").split("\n")[0]
                elif phrase == "exit":
                    description = self.exit_help()
            elif word in self.group_help:
                description = self.group_help[word]
            if description or word not in entries:
                entries[word] = description
        command = commands.get(" ".join(words))
        if command is not None and not partial:
            # what the command itself can still take
            if _accepts(command, []):
                entries["<cr>"] = ""
            elif not entries:
                entries.update({argument: "" for argument in _usage(command).split()})
        if not entries:
            return "% Unrecognized command\n"
        width = max(len(word) for word in entries)
        return "".join(
            f"  {word:<{width}}  {description}".rstrip() + "\n" for word, description in sorted(entries.items())
        )

    def question_mark_is_text(self, text):
        """
        :returns: True if a ``?`` typed after this text is a character of the text, as in the description of a port
        """

        words = text.split()
        commands = self.commands()
        for count in range(len(words), 0, -1):
            command = commands.get(" ".join(words[:count]))
            if command is not None:
                takes_text = any(
                    p.kind is inspect.Parameter.VAR_POSITIONAL for p in inspect.signature(command).parameters.values()
                )
                return takes_text and len(words) > count
        return False

    async def help(self):
        """
        Show the available commands
        """

        rows = []
        for name, command in sorted(self.commands().items()):
            doc = inspect.getdoc(command) or ""
            rows.append((name, doc.splitlines()[0] if doc else ""))
        rows.append(("exit", self.exit_help()))
        width = max(len(name) for name, _ in rows)
        lines = [f"{name:<{width}}  {text}".rstrip() for name, text in rows]
        return "\n".join(lines) + "\n"

    async def execute(self, line):
        """
        Runs one command line.

        :param line: the text typed by the user
        :returns: the text to show, an empty string if there is nothing to show
        """

        try:
            words = shlex.split(line)
        except ValueError as e:
            return f"Invalid command line: {e}\n"
        if not words:
            return ""
        commands = self.commands()
        # the longest command matching the first words, the other words are its arguments
        for count in range(len(words), 0, -1):
            name = " ".join(words[:count])
            if name in commands:
                break
        else:
            return f"Unknown command '{words[0]}', type help for available commands\n"
        command, args = commands[name], words[count:]
        if not _accepts(command, args):
            return f"Usage: {name} {_usage(command)}".rstrip() + "\n"
        try:
            result = await command(*args)
        except self.error_types as e:
            return f"{e}\n"
        except Exception:
            log.exception(f"Command '{name}' of the embedded shell failed")
            return "The command failed\n"
        return result or ""

    async def run(self, input, output, send):
        """
        Serves one client until it types ``exit`` or the task is cancelled.

        :param input: prompt-toolkit input receiving what the client types
        :param output: prompt-toolkit output drawing on the client's terminal
        :param send: function showing a text on the client's terminal
        """

        key_bindings = KeyBindings()

        @key_bindings.add("?", eager=True)
        def _(event):
            text = event.current_buffer.document.text_before_cursor
            if self.question_mark_is_text(text):
                event.current_buffer.insert_text("?")
            else:
                # as on a Cisco switch the line with the ?  stays, the help follows it and the prompt comes back below
                run_in_terminal(lambda: send(f"{self.prompt()}{text}?\n{self.context_help(text)}"))

        session = PromptSession(
            key_bindings=key_bindings,
            completer=WordCompleter(self.completions, sentence=True),
            history=InMemoryHistory(),
            # the candidates are listed above the prompt, as in a shell, and no room is kept free for a menu
            complete_style=CompleteStyle.READLINE_LIKE,
            complete_while_typing=False,
            reserve_space_for_menu=0,
            input=input,
            output=output,
        )
        if self._welcome_message:
            send(self._welcome_message)
        while True:
            try:
                # otherwise prompt-toolkit takes over the SIGINT of the whole server, a Ctrl-C of the client is only a key
                line = await session.prompt_async(self.prompt(), handle_sigint=False)
            except EOFError:
                # Ctrl-D, as in most shells nothing more than an empty line is expected
                continue
            except KeyboardInterrupt:
                continue
            if line.strip() in ("exit", "quit"):
                if self.exit_mode():
                    break
                continue
            output_text = await self.execute(line)
            if output_text:
                send(output_text)


class _Stdout:
    """What prompt-toolkit writes the terminal codes to: the client's telnet connection."""

    encoding = "utf-8"

    def __init__(self, writer):
        self._writer = writer

    def write(self, data):
        self._writer.write(data.encode(self.encoding, errors="replace"))

    def flush(self):
        pass

    def isatty(self):
        return True


class _ShellConnection(TelnetConnection):
    """One telnet client and its shell session."""

    def __init__(self, reader, writer, shell, window_size_changed_callback=None):
        super().__init__(reader, writer, window_size_changed_callback)
        self._shell = shell.session()
        self._size = Size(rows=24, columns=80)
        self._input = None
        self._input_context = contextlib.ExitStack()
        self._task = None

    async def connected(self):
        self._input = self._input_context.enter_context(create_pipe_input())
        # no cursor position requests: a browser terminal would not answer them
        output = Vt100_Output(_Stdout(self.writer), lambda: self._size, term="xterm", enable_cpr=False)
        self._task = asyncio.get_running_loop().create_task(self._run(output))

    async def _run(self, output):
        try:
            # prompt-toolkit shares one "current application" per process unless each client has its own session
            with create_app_session(input=self._input, output=output):
                await self._shell.run(self._input, output, self._send)
        finally:
            self.close()

    def _send(self, text):
        self.writer.write(text.replace("\n", "\r\n").encode("utf-8", errors="replace"))

    async def feed(self, data):
        if self._input is not None:
            self._input.send_bytes(data)

    async def window_size_changed(self, columns, rows):
        self._size = Size(rows=rows, columns=columns)

    async def disconnected(self):
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._input_context.close()
        self._input = None

    def close(self):
        super().close()
        with contextlib.suppress(Exception):
            self.writer.close()


def _accepts(command, args):
    """Checks that a command could be called with these arguments."""

    try:
        inspect.signature(command).bind(*args)
    except TypeError:
        return False
    return True


def _usage(command):
    """Arguments of a command as text, for example ``<port>``."""

    parameters = inspect.signature(command).parameters.values()
    return " ".join(f"<{p.name}>" if p.default is p.empty else f"[{p.name}]" for p in parameters)


class EmbedShellServer:
    """
    Telnet server giving access to an :class:`EmbedShell`.

    :param shell: the shell to serve
    """

    def __init__(self, shell):
        self._shell = shell
        self._telnet = None

    @property
    def running(self):
        return self._telnet is not None

    async def start(self, host, port):
        """
        Starts listening.

        :raises OSError: if the port cannot be used
        """

        if self._telnet is not None:
            return

        def connection_factory(reader, writer, window_size_changed_callback):
            return _ShellConnection(reader, writer, self._shell, window_size_changed_callback)

        telnet = AsyncioTelnetServer(echo=True, naws=True, connection_factory=connection_factory, keepalive_interval=0)
        await telnet.start(host, port)
        self._telnet = telnet

    async def stop(self):
        """
        Stops listening and disconnects the clients.
        """

        telnet, self._telnet = self._telnet, None
        if telnet is not None:
            await telnet.close()
