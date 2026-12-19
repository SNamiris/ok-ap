"""Exercise terminal navigation and dispatch against an isolated account."""

from collections import Counter
from unittest.mock import Mock, patch

import numpy as np
from ok import WaitFailedException
from ok.feature.Box import Box

from src.data.home_buildings import HomeBuilding
from src.home.scheduler import TerminalRunner
from src.home.workshop import Running, Workshop
from tests.test_super_queue_host import QueueFixture

WOOD, STONE = 300000, 301000
BOARD, SALT = 350000, 353006


class TerminalDispatchTests(QueueFixture):
    def test_lost_scroll_confirmation_does_not_misroute_the_next_two_stations(self):
        with self.home.edit() as state:
            state.request(BOARD, 3)
            state.request(SALT, 1)

        # Identical workbench icons occupy the same screen position on different pages.
        pages = ({1: HomeBuilding.WORKBENCH}, {13: HomeBuilding.WORKBENCH, 14: HomeBuilding.MILL})
        frames = [np.zeros((1080, 1920, 3), dtype=np.uint8) for _ in pages]
        page = 0
        moves, clicks, recovered = [], [], []
        task = Mock()
        runner = TerminalRunner(task, self.home)
        nav = runner.nav
        task.next_frame.side_effect = lambda: frames[page]
        task.box_of_screen.return_value = Box(0, 0, 1920, 1080)
        task.active_time.return_value = 0

        def loop(time_out, **kwargs):
            for _ in range(50):
                yield frames[page]

        def scroll(x, y, count, **kwargs):
            nonlocal page
            destination = int(count < 0)
            if page == destination:
                return
            page = destination
            moves.append(page)
            if moves == [1, 0]:
                raise WaitFailedException("Lost frame after scrolling to the first workbench")

        def cards(building, frame=None):
            return {
                (0, col): Box(241 + 347 * col, 254, 124, 112)
                for col, kind in enumerate(pages[page].values())
                if kind == building
            }

        def click(card, **kwargs):
            col = round((card.center()[0] - 303) / 347)
            clicks.append(tuple(pages[page])[col])

        def enqueue(worker, batch, before_start):
            worker.idle_slot = 0
            before_start(batch.quantity)
            return Running(batch, 0, 0)

        recover = runner._recover_list

        def track_recovery():
            recover()
            recovered.append(runner.page)
            task.scroll_relative.reset_mock()

        task.loop.side_effect = loop
        task.scroll_relative.side_effect = scroll
        task.ocr.side_effect = lambda *a, **kw: [
            Box(227 + 347 * col, 190, 60, 20, name=f"NO.{number}") for col, number in enumerate(pages[page])
        ]
        task.click_box.side_effect = click
        nav.cards = cards
        nav.close = close = Mock()
        nav.list_ready = lambda frame: len(clicks) == close.call_count
        nav.on_building = lambda frame, building: not nav.list_ready(frame) and pages[page][clicks[-1]] == building
        nav.leave_list = Mock()
        with (
            patch.object(Workshop, "enqueue", enqueue),
            patch.object(runner, "_recover_list", track_recovery),
        ):
            runner.advance(threshold=0, counts=Counter({WOOD: 9, STONE: 3}))
        self.assertEqual(recovered, [None])
        self.assertEqual(moves, [1, 0, 1])
        # After recovery go directly down to #13. The mill is already on the same page.
        task.scroll_relative.assert_called_once()
        self.assertLess(task.scroll_relative.call_args.args[2], 0)
        self.assertEqual(clicks, [13, 14])
        self.assertEqual([(s.item, s.quantity) for s in self.home.read().slots], [(BOARD, 3), (SALT, 1)])
