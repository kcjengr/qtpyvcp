"""Which program lines move to a position in machine coordinates.

The parser tells the G53, G28 or G30 of a block only at the next callback, and
a block without a callback, like M5, hides it. Then the text of the program is
looked up. The parser gives line numbers without the name of the file, so the
texts of the called subroutine files are read too.
"""

import os
import re

# A quick search over a whole file; CODE decides, without the comments.
CANDIDATE = re.compile(r"[Gg][ \t0]*(?:5[ \t]*3|2[ \t]*8|3[ \t]*0)")
CODE = re.compile(r"G0*(?:53|28|30)(?:\.0*)?(?![\d.])")
# An axis or arc word; FIX[...] is a function.
MOVE = re.compile(r"(?:[YZABCUVWIJK]|(?<!FI)X)[-+.\d#\[]")
FLOW = re.compile(r"/?(?:N[\d.]+)?O")
CALL = re.compile(r"^\s*/?\s*O\s*(?:<([^>]+)>|(\d+))\s*(CALL|SUB)", re.I | re.M)


class ProgramText:
    def __init__(self, text):
        self._lines = text.split("\n")
        self.machine_lines = set()
        number, position = 1, 0
        for match in CANDIDATE.finditer(text):
            number += text.count("\n", position, match.start())
            position = match.start()
            if CODE.search(self._words(number)):
                self.machine_lines.add(number)
        names = {"CALL": set(), "SUB": set()}
        for name, digits, word in CALL.findall(text):
            names[word.upper()].add("".join((name or digits).split()).lower())
        self.called_files = names["CALL"] - names["SUB"]

    def _words(self, number):
        return re.sub(r"\([^)]*\)|;.*|<[^>]*>|\s", "",
                      self._lines[number - 1]).upper()

    def fits(self, line_number, next_line):
        """True when a move on *line_number* can be followed by *next_line*."""
        if not 1 <= line_number <= len(self._lines):
            return False
        if (line_number not in self.machine_lines
                and not self._moves(self._words(line_number))):
            return False
        if next_line < 1:       # LinuxCNC's own move, or the end
            return True
        for number in range(line_number + 1, len(self._lines) + 1):
            if number == next_line:
                return True
            words = self._words(number)
            if FLOW.match(words):
                return True
            if self._moves(words):
                return False
        return True

    @staticmethod
    def _moves(words):
        return not words.startswith("#") and MOVE.search(words) is not None


class MachineLines:
    """Answers whether the line just read has a G53, G28 or G30."""

    def __init__(self, filename, folders):
        self._program = self._read(filename) or ProgramText("")
        self._subroutines = []
        waiting, seen = list(self._program.called_files), set()
        while waiting:
            name = waiting.pop()
            if name in seen:
                continue
            seen.add(name)
            found = next(filter(None, (
                self._read(os.path.join(folder, name + ".ngc"))
                for folder in folders)), None)
            if found:
                self._subroutines.append(found)
                waiting.extend(found.called_files)
        self._numbers = self._program.machine_lines.union(
            *(text.machine_lines for text in self._subroutines))

    @staticmethod
    def _read(filename):
        try:
            with open(filename, errors="replace") as program:
                return ProgramText(program.read())
        except OSError:
            return None

    def __call__(self, line_number, next_line):
        if line_number not in self._numbers:
            return False
        if self._program.fits(line_number, next_line):
            return line_number in self._program.machine_lines
        fitting = [text for text in self._subroutines
                   if text.fits(line_number, next_line)]
        return bool(fitting) and all(
            line_number in text.machine_lines for text in fitting)
