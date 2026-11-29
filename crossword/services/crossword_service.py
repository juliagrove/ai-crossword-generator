import json
import os
import random
from itertools import combinations
from pathlib import Path

from .llm_service import clue_generator
from crossword.observability import generation_context, log_event, timed_stage


class CrosswordService:
    """
    Builds a full crossword grid (letters + numbering + clue lists)
    from a dict of {word: clue} pairs.
    """

    _LAYOUT_ATTEMPTS = 12
    _REPAIR_PASSES = 2
    _REPAIR_CANDIDATES = 6
    _REPAIR_GROUP_LIMIT = 24
    _REPAIR_BRANCH_WIDTH = 3
    # Shared across both passes; counts speculative word insertions, not layouts.
    _REPAIR_NODE_LIMIT = 64

    def __init__(self, clue_generator):
        self._clue_generator = clue_generator

    def generate(self, category: str, size: str, mode="fast"):
        """
        Public entrypoint: returns (grid, across_clues, down_clues)
        """
        sample_mode = os.getenv("USE_SAMPLE_CROSSWORD_DATA", "false").lower() == "true"
        with generation_context(), timed_stage(
            "generation", size=size, generation_mode=mode, requested_entries=self._get_num_words(size),
            sample_mode=sample_mode, category_length=len(category),
        ) as details:
            if sample_mode:
                with timed_stage("clues.sample") as sample_details:
                    clues = self._load_sample_data()
                    sample_details["entries"] = len(clues)
            else:
                clues = self._clue_generator.generate(category, self._get_num_words(size), mode=mode)

            with timed_stage("grid.build", candidate_entries=len(clues)) as grid_details:
                crossword_filled, words_placed = self._build_grid(clues)
                grid_details.update(placed_entries=len(words_placed), unplaced_entries=len(clues) - len(words_placed))
            with timed_stage("grid.finalize"):
                first_letters, across_clues, down_clues = self._build_clues(clues, words_placed)
                numbered_grid = self._add_numbers_to_grid(crossword_filled, first_letters)
                final_grid = self._simplify_grid(numbered_grid)
            details.update(
                candidate_entries=len(clues), placed_entries=len(words_placed),
                rows=len(final_grid), columns=len(final_grid[0]) if final_grid else 0,
            )
            return final_grid, across_clues, down_clues

    def _get_num_words(self, size):
        sizes = {"small": 20, "medium": 50, "large": 80, "XL": 100}
        return sizes.get(size, 40)

    def _load_sample_data(self):
        """
        Instead of calling the API, use premade crosswords for testing
        """
        sample_path = (
            Path(__file__).resolve().parent.parent / "tests" / "large_sample.json"
        )
        with open(sample_path) as f:
            return json.load(f)

    def _build_clues(self, clues, words_placed):
        # add clues to words dict
        for word in clues:
            if word in words_placed:
                words_placed[word]["clue"] = clues[word]

        across_clues = []
        down_clues = []

        for word, info in words_placed.items():
            entry = {"word": word, "number": info["number"], "clue": info["clue"]}
            if info["direction"] == "h":
                across_clues.append(entry)
            elif info["direction"] == "v":
                down_clues.append(entry)

        first_letters = {
            info["number"]: info["first_letter"] for info in words_placed.values()
        }
        return first_letters, across_clues, down_clues

    def _build_grid(self, clues):
        words = list(clues.keys())
        grid_size = max(len(word) for word in words) + 20  # padding for intersections
        starting_words = sorted(words, key=len, reverse=True)[:4]
        # Keep searches reproducible without changing the process-wide RNG.
        rng = random.Random(0)
        best_layout = None
        best_score = None
        seen_orders = set()
        with timed_stage("grid.layouts", max_attempts=self._LAYOUT_ATTEMPTS) as details:
            for attempt in range(self._LAYOUT_ATTEMPTS):
                first_word = starting_words[attempt % len(starting_words)]
                remaining = [word for word in words if word != first_word]
                if attempt == 1:
                    remaining.sort(key=len, reverse=True)
                elif attempt > 1:
                    rng.shuffle(remaining)
                order = (first_word, *remaining)
                if order in seen_orders:
                    continue
                seen_orders.add(order)

                grid, placed = self._build_grid_attempt(order, grid_size)
                score = self._layout_score(grid, placed)
                if best_score is None or score > best_score:
                    best_layout = grid, placed
                    best_score = score
            details.update(attempts=len(seen_orders), placed_entries=len(best_layout[1]))
        with timed_stage(
            "grid.repair", node_limit=self._REPAIR_NODE_LIMIT, max_passes=self._REPAIR_PASSES,
        ) as details:
            result = self._repair_layout(*best_layout)
            details["placed_entries"] = len(result[1])
            return result

    def _word_neighbors(self, grid, placed):
        """Build the word graph from crossing ownership, not touching letters."""
        by_number = {info["number"]: word for word, info in placed.items()}
        neighbors = {word: set() for word in placed}
        for row in grid:
            for cell in row:
                across = by_number.get(cell["across_number"])
                down = by_number.get(cell["down_number"])
                if across is not None and down is not None:
                    neighbors[across].add(down)
                    neighbors[down].add(across)
        return neighbors

    def _valid_backbone(self, grid, placed):
        """Require a connected word graph with no unowned adjacent letter runs."""
        if not placed:
            return False
        neighbors = self._word_neighbors(grid, placed)
        visited = set()
        pending = [next(iter(placed))]
        while pending:
            word = pending.pop()
            if word not in visited:
                visited.add(word)
                pending.extend(neighbors[word] - visited)
        if len(visited) != len(placed):
            return False

        for r, row in enumerate(grid):
            for c, cell in enumerate(row):
                if cell["letter"] == "-":
                    continue
                for nr, nc, key in (
                    (r + 1, c, "down_number"),
                    (r, c + 1, "across_number"),
                ):
                    if nr >= len(grid) or nc >= len(row):
                        continue
                    other = grid[nr][nc]
                    if other["letter"] != "-":
                        if cell[key] is None or cell[key] != other[key]:
                            return False
        return True

    def _without_words(self, grid, placed, removed_words):
        """Rebuild an independent backbone, preserving shared letters and numbers."""
        backbone = [
            [
                {"letter": "-", "across_number": None, "down_number": None}
                for _ in row
            ]
            for row in grid
        ]
        retained = {
            word: dict(info)
            for word, info in placed.items()
            if word not in removed_words
        }
        for word, info in retained.items():
            row, col = info["first_letter"]
            self._place_letters(
                backbone, word, row, col, info["direction"], 0, info["number"]
            )
        return backbone, retained

    def _repair_groups(self, grid, placed):
        """Target weak arms, their neighbors, and pairs of weak words."""
        ranked = []
        for word, info in placed.items():
            row, col = info["first_letter"]
            dr, dc = (0, 1) if info["direction"] == "h" else (1, 0)
            crossings = longest_run = run = 0
            for k in range(len(word)):
                cell = grid[row + dr * k][col + dc * k]
                if (
                    cell["across_number"] is not None
                    and cell["down_number"] is not None
                ):
                    crossings += 1
                    run = 0
                else:
                    run += 1
                    longest_run = max(longest_run, run)
            ranked.append(((crossings, -longest_run, -len(word)), word))
        ranked.sort(key=lambda entry: entry[0])
        candidates = [word for _, word in ranked[:self._REPAIR_CANDIDATES]]
        neighbors = self._word_neighbors(grid, placed)
        groups = [(word,) for word in candidates]
        groups.extend(
            (word, neighbor)
            for word in candidates
            for neighbor in sorted(neighbors[word])
        )
        groups.extend(combinations(candidates, 2))
        unique = {}
        for group in groups:
            unique.setdefault(frozenset(group), group)
        return list(unique.values())[:self._REPAIR_GROUP_LIMIT]

    def _repair_layout(self, grid, placed):
        """Backtrack over small branches with a shared, deterministic node budget."""
        best_grid, best_placed = grid, placed
        best_score = self._layout_score(grid, placed)
        nodes_left = self._REPAIR_NODE_LIMIT

        def explore(trial_grid, trial_placed, remaining):
            nonlocal best_grid, best_placed, best_score, nodes_left
            if not remaining:
                score = self._layout_score(trial_grid, trial_placed)
                if score > best_score and score[1] >= best_score[1]:
                    best_grid, best_placed, best_score = trial_grid, trial_placed, score
                return
            if nodes_left <= 0:
                return

            # Trying either word first lets a moved branch create new crossings.
            for word in remaining:
                placements = self._ranked_placements(trial_grid, word)
                for placement in placements[:self._REPAIR_BRANCH_WIDTH]:
                    if nodes_left <= 0:
                        return
                    nodes_left -= 1
                    next_grid = [[dict(cell) for cell in row] for row in trial_grid]
                    next_placed = {
                        entry: dict(info) for entry, info in trial_placed.items()
                    }
                    row, col, direction, letter_index = placement
                    self._place_letters(
                        next_grid, word, *placement, placed[word]["number"]
                    )
                    start = (
                        (row, col - letter_index)
                        if direction == "h"
                        else (row - letter_index, col)
                    )
                    next_placed[word] = {
                        **placed[word],
                        "direction": direction,
                        "first_letter": start,
                    }
                    explore(
                        next_grid,
                        next_placed,
                        tuple(entry for entry in remaining if entry != word),
                    )

        for _ in range(self._REPAIR_PASSES):
            if nodes_left <= 0 or len(best_placed) < 2:
                break
            previous_score = best_score
            for removed in self._repair_groups(best_grid, best_placed):
                if nodes_left <= 0:
                    break
                backbone, retained = self._without_words(
                    best_grid, best_placed, removed
                )
                if self._valid_backbone(backbone, retained):
                    explore(backbone, retained, removed)
            if best_score == previous_score:
                break
        log_event("grid.repair.search", nodes_used=self._REPAIR_NODE_LIMIT - nodes_left, budget_exhausted=nodes_left <= 0)
        return best_grid, best_placed

    def _build_grid_attempt(self, words, grid_size):
        """Build one layout from an ordered sequence, starting with its first word."""
        mid_row = grid_size // 2

        # initialize grid
        crossword = [
            [
                {
                    "letter": "-",
                    "across_number": None,
                    "down_number": None,
                }
                for _ in range(grid_size)
            ]
            for _ in range(grid_size)
        ]
        first_word, *remaining = words
        start_col = (grid_size - len(first_word)) // 2

        # place the first word
        # tag all its cells with across_number = 1
        for offset, letter in enumerate(first_word):
            cell = crossword[mid_row][start_col + offset]
            cell["letter"] = letter
            cell["across_number"] = 1
        crossword_filled, words_placed = self._create_crossword(remaining, crossword)

        # adds first word to start of the word dict
        words_placed = {
            first_word: {
                "number": 1,
                "direction": "h",
                "first_letter": (mid_row, start_col),
            },
            **words_placed,
        }
        return crossword_filled, words_placed

    def _grid_bounds(self, grid):
        occupied = [
            (r, c)
            for r, row in enumerate(grid)
            for c, cell in enumerate(row)
            if cell["letter"] != "-"
        ]
        if not occupied:
            return None
        rows, cols = zip(*occupied)
        return min(rows), min(cols), max(rows), max(cols)

    def _layout_score(self, grid, placed):
        """Keep the most words, then favor density, crossings, and a compact shape."""
        bounds = self._grid_bounds(grid)
        if bounds is None:
            return 0, 0, 0, 0
        min_r, min_c, max_r, max_c = bounds
        height, width = max_r - min_r + 1, max_c - min_c + 1
        filled = crossings = 0
        for row in grid:
            for cell in row:
                if cell["letter"] != "-":
                    filled += 1
                    if (
                        cell["across_number"] is not None
                        and cell["down_number"] is not None
                    ):
                        crossings += 1
        return len(placed), filled / (height * width), crossings, -(height + width)

    def _placement_score(self, grid, word, start_r, start_c, direction, bounds):
        """Prefer crossings, less expansion, and shorter runs of uncrossed letters."""
        dr, dc = (0, 1) if direction == "h" else (1, 0)
        end_r = start_r + dr * (len(word) - 1)
        end_c = start_c + dc * (len(word) - 1)
        min_r, min_c, max_r, max_c = bounds
        old_height, old_width = max_r - min_r + 1, max_c - min_c + 1
        height = max(max_r, end_r) - min(min_r, start_r) + 1
        width = max(max_c, end_c) - min(min_c, start_c) + 1

        crossings = longest_run = run = 0
        for k in range(len(word)):
            cell = grid[start_r + dr * k][start_c + dc * k]
            if cell["letter"] != "-":
                crossings += 1
                run = 0
            else:
                run += 1
                longest_run = max(longest_run, run)
        return (
            crossings,
            -(height * width - old_height * old_width),
            -longest_run,
            -(height + width - old_height - old_width),
        )

    # Checks if words can be placed at given cell
    def _can_place(self, grid, word, row, col, d, letter_index, empty="-"):
        """Validate every crossing, allowing only perpendicular word overlaps."""
        if not grid or not grid[0] or not word or d not in ("h", "v"):
            return False

        rows = len(grid)
        cols = len(grid[0])
        if not (0 <= row < rows and 0 <= col < cols):
            return False
        if not 0 <= letter_index < len(word):
            return False

        def letter_at(r, c):
            return grid[r][c]["letter"]

        # The proposed anchor must actually cross an existing matching letter.
        if letter_at(row, col) != word[letter_index]:
            return False

        dr, dc = (0, 1) if d == "h" else (1, 0)
        start_r, start_c = row - dr * letter_index, col - dc * letter_index
        end_r = start_r + dr * (len(word) - 1)
        end_c = start_c + dc * (len(word) - 1)
        if not (0 <= start_r < rows and 0 <= start_c < cols):
            return False
        if not (0 <= end_r < rows and 0 <= end_c < cols):
            return False

        # Don't join the new word to letters immediately before or after it.
        for r, c in ((start_r - dr, start_c - dc), (end_r + dr, end_c + dc)):
            if 0 <= r < rows and 0 <= c < cols and letter_at(r, c) != empty:
                return False

        own_number = "across_number" if d == "h" else "down_number"
        crossing_number = "down_number" if d == "h" else "across_number"
        for k, ch in enumerate(word):
            r, c = start_r + dr * k, start_c + dc * k
            cell = grid[r][c]
            if cell["letter"] != empty:
                if cell["letter"] != ch:
                    return False
                if cell.get(own_number) is not None:
                    return False
                if cell.get(crossing_number) is None:
                    return False
            else:
                # New letters must not touch words on either side.
                for nr, nc in ((r - dc, c - dr), (r + dc, c + dr)):
                    if 0 <= nr < rows and 0 <= nc < cols:
                        if letter_at(nr, nc) != empty:
                            return False
        return True

    def _find_placement(self, grid, word):
        """Return the strongest legal placement, if any."""
        placements = self._ranked_placements(grid, word)
        return placements[0] if placements else None

    def _ranked_placements(self, grid, word):
        """Rank distinct legal placements for greedy placement and repair search."""
        bounds = self._grid_bounds(grid)
        if bounds is None:
            return []
        positions = {}
        for row, cells in enumerate(grid):
            for col, cell in enumerate(cells):
                if cell["letter"] != "-":
                    positions.setdefault(cell["letter"], []).append((row, col))

        ranked = []
        seen = set()
        for letter_index, letter in enumerate(word):
            for row, col in positions.get(letter, ()):
                for direction in ("h", "v"):
                    dr, dc = (0, 1) if direction == "h" else (1, 0)
                    start_r = row - dr * letter_index
                    start_c = col - dc * letter_index
                    key = start_r, start_c, direction
                    if key in seen:
                        continue
                    seen.add(key)
                    if not self._can_place(
                        grid, word, row, col, direction, letter_index
                    ):
                        continue
                    score = self._placement_score(
                        grid, word, start_r, start_c, direction, bounds
                    )
                    ranked.append((score, (row, col, direction, letter_index)))
        ranked.sort(key=lambda entry: entry[0], reverse=True)
        return [placement for _, placement in ranked]

    # Place letters on grid, assuming can_place is true
    def _place_letters(self, grid, word, row, col, d, letter_index, clue_number):
        if d == "h":
            start_c = col - letter_index
            for k, ch in enumerate(word):
                cell = grid[row][start_c + k]
                cell["letter"] = ch
                if cell.get("across_number") is None:
                    cell["across_number"] = clue_number
        else:  # 'v'
            start_r = row - letter_index
            for k, ch in enumerate(word):
                cell = grid[start_r + k][col]
                cell["letter"] = ch
                if cell.get("down_number") is None:
                    cell["down_number"] = clue_number
        return grid

    # Build crossword grid
    def _create_crossword(self, words, crossword):
        """
        Builds the crossword grid.

        crossword:
            {
                "letter": "-",
                "across_number": None,
                "down_number": None,
            }

        Returns:
            crossword (updated),
            kept_words: {
                word: {
                    "number": clue number,
                    "direction": "h" or "v",
                    "first_letter": (row, col),
                }
            }
        """
        kept_words = {}
        number = 1
        remaining = list(words)
        while remaining:
            unplaced = []
            for word in remaining:
                placement = self._find_placement(crossword, word)
                if placement is None:
                    unplaced.append(word)
                    continue

                row, col, direction, letter_index = placement
                number += 1
                self._place_letters(
                    crossword, word, row, col, direction, letter_index, number
                )
                if direction == "v":
                    first_letter = (row - letter_index, col)
                else:
                    first_letter = (row, col - letter_index)
                kept_words[word] = {
                    "number": number,
                    "direction": direction,
                    "first_letter": first_letter,
                }

            # Retry skipped words only if this pass created new intersections.
            if len(unplaced) == len(remaining):
                break
            remaining = unplaced
        return crossword, kept_words

    # append the number to indicies of lists that match the first letter of words
    def _add_numbers_to_grid(self, grid, number_coords):
        for number, (r, c) in number_coords.items():
            if 0 <= r < len(grid) and 0 <= c < len(grid[0]):
                cell = grid[r][c]
                existing = cell.get("label")
                if existing is None:
                    cell["label"] = str(number)
                # case when cell is the start letter of 2 words
                else:
                    existing_str = str(existing)
                    parts = {p.strip() for p in existing_str.split("/")}
                    if str(number) not in parts:
                        cell["label"] = existing_str + "/" + str(number)
        return grid

    # Removes exterior rows and columns if they're all "black squares"
    def _simplify_grid(self, grid):
        # remove all rows that are all '-'
        filtered_rows = [
            row for row in grid if not all(cell["letter"] == "-" for cell in row)
        ]

        # drop leading empty columns
        while filtered_rows and all(row[0]["letter"] == "-" for row in filtered_rows):
            filtered_rows = [row[1:] for row in filtered_rows]

        # drop trailing empty columns
        while filtered_rows and all(row[-1]["letter"] == "-" for row in filtered_rows):
            filtered_rows = [row[:-1] for row in filtered_rows]

        return filtered_rows


crossword_service = CrosswordService(clue_generator)
