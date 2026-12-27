"""Works out which word is next when moving with a controller's D-pad.

Knows nothing about controllers or windows: it is given where each word is on
the screen and answers questions like "what is to the right of this one".
"""
from __future__ import annotations


class _Word:
    def __init__(self, index, block, box):
        self.index = index
        self.block = block
        x, y, w, h = box
        self.x, self.y = x + w / 2, y + h / 2       # centre
        self.size = max(w, h)


class WordMap:
    """The words of one screen, in reading order.

    `words` is a list of (index, block, char_boxes) in reading order, where
    char_boxes are the (x, y, w, h) of the word's characters and `block` says
    which block of text it belongs to.
    """

    def __init__(self, words):
        self._lines = []            # each a list of _Word, in reading order
        self._where = {}            # word index -> (line number, position)
        self._vertical = {}         # block -> whether it is written downwards

        by_block = {}
        for index, block, boxes in words:
            if boxes:
                by_block.setdefault(block, []).append((index, boxes))
        for block, entries in by_block.items():
            boxes = [b for _, bs in entries for b in bs]
            self._vertical[block] = self._is_vertical(boxes)
            self._add_lines(block, entries)

    @staticmethod
    def _is_vertical(boxes):
        """Whether consecutive characters mostly go down rather than across."""
        down = across = 0
        for (ax, ay, *_), (bx, by, *_) in zip(boxes, boxes[1:]):
            if abs(by - ay) > abs(bx - ax):
                down += 1
            else:
                across += 1
        return down > across

    def _add_lines(self, block, entries):
        vertical = self._vertical[block]
        line = []
        for index, boxes in entries:
            # A word that wraps counts as being where it starts.
            word = _Word(index, block, boxes[0])
            if line:
                last = line[-1]
                moved = (abs(word.x - last.x) if vertical
                         else abs(word.y - last.y))
                if moved > 0.6 * max(word.size, last.size):
                    self._lines.append(line)
                    line = []
            line.append(word)
        if line:
            self._lines.append(line)
        for n, words in enumerate(self._lines):
            for pos, word in enumerate(words):
                self._where[word.index] = (n, pos)

    def __contains__(self, index):
        return index in self._where

    def _get(self, index):
        n, pos = self._where[index]
        return self._lines[n][pos]

    def start(self):
        """Where to begin: the first word of the block with the most words.

        On a game screen that is nearly always the dialogue. The first word in
        reading order is often a menu or a health bar.
        """
        counts = {}
        for line in self._lines:
            counts[line[0].block] = counts.get(line[0].block, 0) + len(line)
        if not counts:
            return None
        biggest = max(counts, key=counts.get)
        return next(line[0].index for line in self._lines
                    if line[0].block == biggest)

    def move(self, index, direction):
        """The word one step from `index`, or `index` itself at an edge.

        direction: "left", "right", "up", "down", "block_prev" or "block_next".
        """
        if index not in self._where:
            return self.start()
        word = self._get(index)
        if direction in ('block_prev', 'block_next'):
            return self._other_block(word, 1 if direction == 'block_next' else -1)
        # Vertical Japanese is read down each column, and the columns go from
        # right to left, so what "next word" and "next line" look like turns.
        if self._vertical[word.block]:
            step = {'down': 1, 'up': -1}.get(direction)
            line_step = {'left': 1, 'right': -1}.get(direction)
        else:
            step = {'right': 1, 'left': -1}.get(direction)
            line_step = {'down': 1, 'up': -1}.get(direction)
        if step:
            return self._step(word, step)
        return self._line(word, line_step, direction)

    def _step(self, word, step):
        n, pos = self._where[word.index]
        pos += step
        if 0 <= pos < len(self._lines[n]):
            return self._lines[n][pos].index
        n += step
        if 0 <= n < len(self._lines):
            return self._lines[n][0 if step > 0 else -1].index
        return word.index

    def _line(self, word, step, direction):
        """The next line of the same text, or else the nearest text that way."""
        n, _ = self._where[word.index]
        vertical = self._vertical[word.block]
        n += step
        if 0 <= n < len(self._lines) and self._lines[n][0].block == word.block:
            along = (lambda w: abs(w.y - word.y)) if vertical else (
                lambda w: abs(w.x - word.x))
            return min(self._lines[n], key=along).index

        dx, dy = {'left': (-1, 0), 'right': (1, 0),
                  'up': (0, -1), 'down': (0, 1)}[direction]
        best = None
        for line in self._lines:
            for other in line:
                if other.block == word.block:
                    continue
                ahead = (other.x - word.x) * dx + (other.y - word.y) * dy
                aside = abs(other.x - word.x) * abs(dy) + abs(other.y - word.y) * abs(dx)
                if ahead <= word.size / 2:
                    continue
                score = ahead + aside
                if best is None or score < best[0]:
                    best = (score, other.index)
        return best[1] if best else word.index

    def _other_block(self, word, step):
        order = []
        for line in self._lines:
            if line[0].block not in order:
                order.append(line[0].block)
        at = order.index(word.block) + step
        if not 0 <= at < len(order):
            return word.index
        return next(line[0].index for line in self._lines
                    if line[0].block == order[at])
