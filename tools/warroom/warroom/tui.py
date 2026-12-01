"""WAR ROOM / TYPEWRITER situation board (Textual). Pure view over the shared DB."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys

from textual.actions import SkipAction
from textual.app import App, ComposeResult
from rich.text import Text
from textual.binding import Binding
from textual.containers import Grid, Horizontal, HorizontalScroll, Vertical
from textual.screen import ModalScreen, Screen
from textual.css.scalar import Unit
from textual.widgets import Button, Collapsible, Footer, Header, RichLog, Select, Static

import time

from . import auth, control
from .config import (ROOT_ENV, Paths, RootError, check_runtime_root, adapter_label, adapters, load_config, ordered_models, registry, retired_notice,
                     refine_models, stage2_models, STAGE2_ADAPTERS)
from .logrender import render_line
from .views import (SELECT_CHROME, SELECT_CHROME_TIGHT, CARD_W, _hhmm, _when, control_columns, select_width, card_text, detail_header, maintainer_card_text,
                    recovery_card_text,
                    model_title, board_footer, detail_meta, scheduled_at, usage_text,
                    refine_display_model, pin_view)
from .logtail import LogTail, redact
from .store import DROP_METHOD, MAINTENANCE_METHOD, REFINE_METHODS, STAGE2_METHOD, STAGE3_METHOD, Store

TMUX_SUP = "warroom-supervisor"
SUPERVISOR_STARTUP_GRACE_SECONDS = 20
SUPERVISOR_RETRY_COOLDOWN_SECONDS = 5
SCHEDULE_HOURS = [(f"{hour:02d}:00", f"{hour:02d}") for hour in range(24)]
DEFAULT_SCHEDULE_HOUR = "09"


def pending_restart_step(paths: Paths) -> tuple[str, str | None] | None:
    """Carry a pending Supervisor restart one step further with the Controller code the operating checkout holds NOW.

    It runs as a fresh process (#5162): this TUI may have been started long before a Controller fix was deployed, and a
    restart must never depend on restarting the TUI. The Controller takes the launcher lock itself."""
    wr = str(paths.repo_root / "tools" / "warroom")
    env = {**os.environ, "PYTHONPATH": wr, ROOT_ENV: str(paths.repo_root)}
    try:
        done = subprocess.run([sys.executable, "-m", "warroom.restart_controller", "--json"], cwd=paths.repo_root, env=env,
                              capture_output=True, text=True, timeout=600)
        result = json.loads(done.stdout.strip().splitlines()[-1])["result"] if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, KeyError, TypeError) as error:
        return "failed", f"Supervisor restart controller 실행 실패: {type(error).__name__}: {error}"
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-1:] or [f"exit {done.returncode}"]
        return "failed", f"Supervisor restart controller 실패: {redact(tail[0])[:300]}"
    return (result[0], result[1]) if result else None


def ensure_supervisor(paths: Paths) -> tuple[str, str | None]:
    """Ensure a Supervisor start is underway without replacing a process that may already be starting.

    The Supervisor lock distinguishes a running process from a stale heartbeat. A second lock serializes TUI launchers
    while the tmux session is inspected/replaced, so concurrent TUI refreshes cannot kill a session another just made.
    Returns (locked|starting|failed, optional error).
    """
    from .supervisor import acquire_lock
    restart = pending_restart_step(paths)
    if restart is not None:
        return restart
    launch_lock = acquire_lock(paths.local / "supervisor-launch.lock")
    if launch_lock is None:
        return "starting", None  # another TUI is checking/starting the shared session
    try:
        supervisor_lock = acquire_lock(paths.lock)
        if supervisor_lock is None:
            # #3378: a live Supervisor started from another checkout (e.g. a removed Codex worktree) keeps loading that
            # code and prompts. Never replace it here (its batches/AI processes stay); report how to restart safely.
            try:
                live_root = paths.runtime_root_file.read_text("utf-8").strip()
            except OSError:
                live_root = ""
            if live_root and live_root != str(paths.repo_root):
                return "failed", (f"실행 중인 Supervisor의 루트({live_root})가 운영 루트({paths.repo_root})와 다릅니다. "
                                  "강제 종료하지 말고 README의 'Supervisor 재시작' 절차를 따르세요.")
            return "locked", None  # heartbeat can lag, but the existing process owns the lock
        supervisor_lock.close()

        def run(command: list[str], *, text: bool = False):
            return subprocess.run(command, capture_output=True, text=text, timeout=2)

        if run(["which", "tmux"]).returncode != 0:
            return "failed", "tmux가 설치되어 있지 않습니다 (`brew install tmux`)."

        existing = run(["tmux", "has-session", "-t", TMUX_SUP])
        if existing.returncode == 0:
            pane = run(["tmux", "display-message", "-p", "-t", TMUX_SUP, "#{pane_dead}"], text=True)
            if pane.returncode != 0:
                return "failed", f"기존 Supervisor tmux 세션 상태 확인 실패: {pane.stderr.strip()}"
            if pane.stdout.strip() != "1":
                return "starting", None  # preserve a live pane; it may be acquiring the lock or starting up
            output = run(["tmux", "capture-pane", "-p", "-t", TMUX_SUP], text=True)
            detail = ("\n".join(redact(line) for line in output.stdout.splitlines()[-8:]).strip()
                      if output.returncode == 0 else redact(output.stderr.strip()))
            removed = run(["tmux", "kill-session", "-t", TMUX_SUP], text=True)
            if removed.returncode != 0:
                check = run(["tmux", "has-session", "-t", TMUX_SUP])
                if check.returncode == 0:
                    return "failed", f"종료된 Supervisor tmux 세션 정리 실패: {removed.stderr.strip()}"
            return "failed", "Supervisor 프로세스가 종료됐습니다. " + (detail or "종료 출력을 남기지 않았습니다.")

        py = sys.executable
        wr = str(paths.repo_root / "tools" / "warroom")
        supervisor_command = shlex.join(["env", f"PYTHONPATH={wr}", f"{ROOT_ENV}={paths.repo_root}", py, "-m", "warroom.supervisor"])
        command = f"tmux set-window-option -t {shlex.quote(TMUX_SUP)} remain-on-exit failed && {supervisor_command}"
        r = run(["tmux", "new-session", "-d", "-s", TMUX_SUP, "-c", str(paths.repo_root), command], text=True)
        if r.returncode == 0:
            return "starting", None
        # A concurrent non-TUI launcher may have created the shared session after our check. Never kill it.
        check = run(["tmux", "has-session", "-t", TMUX_SUP])
        if check.returncode == 0:
            return "starting", None
        return "failed", f"Supervisor tmux 시작 실패: {r.stderr.strip()}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "failed", f"Supervisor 자동 시작 명령 실패: {exc}"
    finally:
        launch_lock.close()


def in_open_select(widget) -> bool:
    return widget is not None and any(isinstance(a, Select) and a.expanded for a in widget.ancestors_with_self)


def switch_region(screen, focused, regions: dict, memory: dict, default: dict) -> None:
    """Tab / Shift+Tab: jump between two focus regions (arrow keys move inside one), remembering the last stop.

    regions: name -> predicate(widget) that says a widget belongs to it; default: name -> widget to land on first.
    """
    here = next((n for n, inside in regions.items() if focused is not None and inside(focused)), None)
    if here is not None:
        memory[here] = focused
    names = list(regions)
    target = names[(names.index(here) + 1) % len(names)] if here else names[0]
    dest = memory.get(target)
    if dest is None or not dest.focusable or dest.screen is not screen:
        dest = default[target]()
    if dest is not None:
        dest.focus()


class Confirm(ModalScreen[bool]):
    """y/N confirmation. Enter, N and Esc all mean No."""
    BINDINGS = [("y", "answer(True)", "Yes"), ("n", "answer(False)", "No"),
                ("escape", "answer(False)", "Cancel"),
                ("left", "focus_button('no')", ""), ("right", "focus_button('yes')", "")]

    def __init__(self, text: str):
        super().__init__()
        self.text = text

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm"):
            yield Static(self.text)
            with Horizontal():
                yield Button("No (N)", id="no", variant="primary")
                yield Button("Yes (Y)", id="yes", variant="error")

    def on_mount(self) -> None:
        self.query_one("#no", Button).focus()

    def action_answer(self, yes: bool) -> None:
        self.dismiss(yes)

    def action_focus_button(self, which: str) -> None:
        """Left/Right pick No (left) / Yes (right); Enter still answers the focused button."""
        self.query_one(f"#{which}", Button).focus()

    def on_button_pressed(self, e: Button.Pressed) -> None:
        e.stop()
        self.dismiss(e.button.id == "yes")


class Card(Static, can_focus=True):
    """One Line. Clicking (or Enter) only opens its detail; it never starts or changes work."""
    BINDINGS = [("enter", "open", "Open"), ("left", "move(0,-1)", ""), ("right", "move(0,1)", ""),
                ("up", "move(-1,0)", ""), ("down", "move(1,0)", "")]

    ROW = 0   # board row: Stage 2 (and the Maintainer) 0, Refinement 1, Drop 2

    def __init__(self, model: str, method: str, card_id: str | None = None, column: str | None = None):
        # Stage 2/3 cards start neutral: colour belongs to a task that exists, never to an idle slot.
        super().__init__("", id=card_id or f"card-{model}-{method}",
                         classes="card empty" if method in (STAGE2_METHOD, *REFINE_METHODS) else "card")
        self.model, self.method = model, method
        self.column = column or model   # the (first) board column this card sits in
        self.span = 1                   # board columns it covers
        self.text_width = CARD_W        # content cells of its text

    def show(self, text, classes: str, visible: bool) -> None:
        """Render the card; an invisible twin keeps the same text (and so the same height) to hold its row."""
        self.update(text)
        self.set_classes(classes + ("" if visible else " ghost"))
        self.can_focus = visible

    def on_click(self) -> None:
        self.action_open()

    def action_open(self) -> None:
        self.app.push_screen(LineDetail(self.model, self.method))

    def action_move(self, drow: int, dcol: int) -> None:
        """Arrow keys move through the board's columns and rows over visible cards; up from the top returns to the
        controls. A vertical move prefers the same column, else the nearest visible card of that row."""
        cards = [c for c in self.app.query(Card) if c.can_focus]
        columns = list(dict.fromkeys(c.column for c in self.app.query(Card)))
        col = columns.index(self.column) + (self.span - 1 if dcol > 0 else 0)
        if dcol:
            row_cards = {c.column: c for c in cards if c.ROW == self.ROW}
            col += dcol
            while 0 <= col < len(columns):
                target = row_cards.get(columns[col]) or next((c for c in cards if c.column == columns[col]), None)
                if target is not None:
                    target.focus()
                    return
                col += dcol
            return
        row = self.ROW + drow
        if row < 0:
            self.app.query_one("#start").focus()
            return
        targets = sorted((c for c in cards if c.ROW == row), key=lambda c: abs(columns.index(c.column) - col))
        if targets:
            targets[0].focus()


class Stage2Card(Card):
    """The Stage 2 card of one Claude/Codex column (board row 1): that model's own Stage 2 Line, shown as an empty
    card while it has no batch."""
    ROW = 0

    def __init__(self, column_model: str):
        super().__init__(column_model, STAGE2_METHOD, card_id=f"card-stage2-{column_model}")
        self.owner_model = column_model

    def action_open(self) -> None:
        self.app.push_screen(LineDetail(self.owner_model, STAGE2_METHOD))


class RefineCard(Card):
    """The one Refinement card (every registered refinement Stage), board row 2 under Stage 2, spanning the Claude and
    Codex columns so its counts fit on one line. Its title is the current batch's own Stage label and the owner model
    is named inside; its detail target follows that owner."""

    ROW = 1
    LINE = STAGE3_METHOD
    CARD_ID = "card-refine"

    def __init__(self, column_model: str, span: int):
        super().__init__(column_model, self.LINE, card_id=self.CARD_ID)
        self.owner_model = column_model
        self.span = span
        self.text_width = CARD_W + (span - 1) * BOARD_COLUMN_W   # one column's content + each further full column
        self.styles.column_span = span

    def get_content_height(self, container, viewport, width: int) -> int:
        # Textual's grid sizes an `auto` row at one column's width even for a spanning cell: at that width the wide
        # lines (the progress bar above all) wrap, the row grows and pushes the Drop row down. Measure at our own width.
        return super().get_content_height(container, viewport, max(width, self.text_width))

    def action_open(self) -> None:
        self.app.push_screen(LineDetail(self.owner_model, self.LINE))


class DropCard(RefineCard):
    """The one Drop card (#10171: D1, ...), board row 3 under Refinement, spanning the same columns. The Drop line is
    the refinement engine's second line and runs beside Refinement; the card shows its own owner and Stage label."""

    ROW = 2
    LINE = DROP_METHOD
    CARD_ID = "card-drop"


class MaintainerCard(Card):
    """Card of the hidden #1555 Maintainer, fixed in the board's third (Maintainer) column. It is a Card for focus,
    arrow keys, Tab and click; Enter/click opens the same Batch Detail as every Line, over the Maintainer Line (#2022)."""

    def __init__(self, model: str):
        super().__init__(model, STAGE2_METHOD, card_id="card-maintainer", column=MAINTAINER_COLUMN)

    def action_open(self) -> None:
        # The model shown is the producer that really runs the Maintainer, not the Board column the card sits in.
        who = control.maintainer_producer(self.app.store, self.app.cfg, self.model)
        self.app.push_screen(LineDetail(who or self.model, MAINTENANCE_METHOD))


class RecoveryCard(Card):
    """Card of the Recovery lane, in the cell directly below the Maintainer card (same column, the next row), whichever
    row the Maintainer sits in. Enter/click opens a read-only Detail: it has no controls."""
    ROW = MaintainerCard.ROW + 1

    def __init__(self):
        super().__init__("recovery", STAGE2_METHOD, card_id="card-recovery", column=MAINTAINER_COLUMN)
        self.set_classes("card empty")

    def action_open(self) -> None:
        self.app.push_screen(RecoveryDetail())


class RecoveryDetail(Screen):
    """Read-only Recovery Detail: cases, state, ownership, blocking unit, session, last report, logs and wait reason."""
    BINDINGS = [("escape", "back", "Back")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield RichLog(id="recovery-detail", wrap=True, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self.refresh_view()
        self.set_interval(5, self.refresh_view)

    def refresh_view(self) -> None:
        log = self.query_one("#recovery-detail", RichLog)
        log.clear()
        watchdog = _watchdog_record(self.app.paths)
        if watchdog:
            log.write(Text(f"watchdog: {watchdog.get('state') or '?'}"
                           + (f" · 실패 조건 {watchdog['failed_key']} (같은 조건 재시도 중단)" if watchdog.get("failed_key") else "")))
        rows = control.recovery_detail(self.app.store)
        if not rows:
            log.write(Text("복구 case 없음"))
        for c in rows:
            log.write(Text(f"#{c['id']} {c['key']} · {c['state']} · {c['kind']}"
                           + (f" · Issue #{c['issue']}" if c["issue"] else "") + (f" · PR #{c['pr']}" if c["pr"] else "")))
            log.write(Text(f"  배치 {c['batches'] or '-'} · 모델 {c['producer'] or '-'} · 세션 {c['session'] or '-'}"))
            unit = c["blocking_unit"] if isinstance(c["blocking_unit"], dict) else {}
            if unit.get("reason"):
                log.write(Text(f"  원인: {unit['reason']}"))
            if c["wait_reason"]:
                log.write(Text(f"  대기: {json.dumps(c['wait_reason'], ensure_ascii=False)}"))
            if isinstance(c["last_report"], dict):
                rep = c["last_report"]
                log.write(Text(f"  보고: STATUS={rep.get('STATUS') or '-'} BOUNDARY={rep.get('BOUNDARY') or '-'} "
                               f"exit={rep.get('exit')} · {rep.get('REMAINING') or rep.get('DONE') or ''}"))
            for r in c["runs"]:
                log.write(Text(f"  실행 #{r['id']} {r['kind']} {r['model'] or ''} exit={r['exit_status'] or '실행 중'} "
                               f"로그 {r['log_file']}"))
            if c["notes"]:
                log.write(Text("  " + c["notes"].strip().splitlines()[-1]))

    def action_back(self) -> None:
        self.app.pop_screen()


def _watchdog_record(paths) -> dict | None:
    try:
        data = json.loads((paths.supervisor_state / "recovery" / "watchdog.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


MAINTAINER_COLUMN = "maintainer"   # the board's fixed third column
BOARD_COLUMN_W = 40                # one board column (card text CARD_W + border, padding and margin)


class BoardFooter(Footer):
    """Keep Textual's docked Footer layout while rendering the board's stateful key legend."""

    def compose(self) -> ComposeResult:
        yield Static(board_footer(), id="board-footer")

    def bindings_changed(self, screen) -> None:
        """The static legend is independent of the active screen's binding set."""


class LineDetail(Screen):
    """Batch Detail for one Line: controls, live Agent Log (tail -f), Run History, Audit Log."""
    BINDINGS = [("escape", "back", "Back"), ("up", "scroll_up", ""),
                ("pageup", "page_up", ""), ("home", "top", ""), ("end", "follow", ""),
                ("left", "control_move(-1)", ""), ("right", "control_move(1)", ""),
                Binding("tab", "switch_region", "", priority=True),
                Binding("shift+tab", "switch_region", "", show=False, priority=True)]

    def __init__(self, model: str, method: str):
        super().__init__()
        self.model, self.method = model, method
        self._region_memory: dict = {}
        self.tail = LogTail(None)
        self._announced: set = set()      # Codex command ids already shown, per displayed log
        self.audit_seen = 0
        self.source = "latest"      # latest | audit | run:<id>
        self.raw = False            # Raw Log vs. human-readable view of the same file
        self.live = False           # the displayed log is still being written
        self._run_ids: tuple = ()
        self._shown_path = None
        self._view_key = None
        self.maint = method == MAINTENANCE_METHOD   # the Maintainer Line: same screen, Issue-scoped facts and controls

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="info")
        with Collapsible(title="Metadata / Details", collapsed=True):
            yield Static(id="meta")
        with Horizontal(id="line-controls"):
            yield Button("Retry", id="retry")
            yield Button("Stop", id="stop", variant="error")
            yield Button("Back (Esc)", id="back")
            yield Button("Clear", id="clear", variant="error")
            yield Button("Drain", id="drain")
            yield Select(SCHEDULE_HOURS, value=DEFAULT_SCHEDULE_HOUR, allow_blank=False, id="drain-time")
            yield Button("Schedule", id="schedule-drain")
            yield Button("Auto-scroll: ON", id="follow")
            yield Button("Raw Log", id="raw")
        yield Select([("Agent Log — 최신 실행", "latest"), ("Audit Log", "audit")], value="latest",
                     allow_blank=False, id="source")
        yield RichLog(id="agentlog", wrap=True, markup=False, highlight=False, max_lines=5000)
        yield Footer(show_command_palette=False)

    def on_mount(self) -> None:
        self.query_one("#drain-time", Select).styles.width = select_width(("00:00",))
        self.set_interval(1.0, self.refresh_view)
        self.refresh_view()
        self.call_after_refresh(self._fit_line_controls)

    def on_resize(self, event) -> None:
        self.call_after_refresh(self._fit_line_controls)

    @staticmethod
    def _declared_width(widget) -> int:
        width = widget.styles.width
        if width is not None and width.unit == Unit.CELLS:
            return int(width.value)
        return widget.outer_size.width or 0

    def _fit_line_controls(self) -> None:
        controls = self.query_one("#line-controls")
        controls.remove_class("narrow")
        widths = [self._declared_width(widget) for widget in controls.children if widget.display]
        if sum(widths) > self.size.width:
            controls.styles.grid_size_columns = control_columns(widths, self.size.width)
            controls.add_class("narrow")

    @property
    def log_w(self) -> RichLog:
        return self.query_one("#agentlog", RichLog)

    # --- log following (only meaningful while the displayed log is live) ---
    def _set_follow(self, on: bool) -> None:
        self.log_w.auto_scroll = on
        self.query_one("#follow", Button).label = f"Auto-scroll: {'ON' if on else 'OFF'}"
        if on:
            self.log_w.scroll_end(animate=False)

    def action_follow(self) -> None:
        if self.live:
            self._set_follow(True)

    def _manual_scroll(self) -> None:
        if self.live:
            self._set_follow(False)

    def action_scroll_up(self) -> None:
        self._manual_scroll()
        self.log_w.scroll_up()

    def action_page_up(self) -> None:
        self._manual_scroll()
        self.log_w.scroll_page_up()

    def action_top(self) -> None:
        self._manual_scroll()
        self.log_w.scroll_home(animate=False)

    def on_mouse_scroll_up(self, event) -> None:
        self._manual_scroll()

    def action_control_move(self, step: int) -> None:
        """Left/Right walk the buttons and the source Select like Tab/Shift+Tab (not inside an open Select)."""
        order = [w for w in (*self.query_one("#line-controls").children, self.query_one("#source"))
                 if w.display and w.focusable]
        if self.focused in order:
            order[(order.index(self.focused) + step) % len(order)].focus()

    def _top_controls(self) -> list:
        return [w for w in (*self.query_one("#line-controls").children, self.query_one("#source"))
                if w.display and w.focusable]

    def action_switch_region(self) -> None:
        """Tab cycles Metadata / Details -> buttons/source -> log; arrows move inside the button row."""
        if in_open_select(self.focused):
            return
        top = self._top_controls()
        metadata = self.query_one(Collapsible)
        metadata_title = metadata.query_one("CollapsibleTitle")
        in_top = lambda w: w in top or any(a is self.query_one("#source") for a in w.ancestors_with_self)
        in_metadata = lambda w: w is metadata_title or any(a is metadata for a in w.ancestors_with_self)
        switch_region(self, self.focused,
                      {"metadata": in_metadata, "top": in_top, "log": lambda w: w is self.log_w},
                      self._region_memory,
                      {"metadata": lambda: metadata_title, "top": lambda: top[0] if top else None,
                       "log": lambda: self.log_w})

    def action_back(self) -> None:
        self.app.pop_screen()

    # --- sources ---
    def _status(self) -> dict:
        """The Line's view. The Maintainer follows the producer that really runs it (config can change between Issues)."""
        app = self.app
        if self.maint:
            self.model = control.maintainer_producer(app.store, app.cfg, self.model) or self.model
            return control.maintainer_status(app.store, app.cfg, self.model)
        return control.line_status(app.store, self.model, self.method)

    def _runs(self):
        return self.app.store.line_runs(self.model, self.method)

    def _run(self, runs):
        if self.source.startswith("run:"):
            rid = int(self.source[4:])
            return next((r for r in runs if r["id"] == rid), None)
        return runs[0] if runs else None

    def _switch(self, source: str) -> None:
        self.source = source
        self._reload()

    def _reload(self) -> None:
        self.log_w.clear()
        self.audit_seen, self._shown_path = 0, None
        self.tail, self._announced = LogTail(None), set()

    def on_select_changed(self, e: Select.Changed) -> None:
        if e.select.id == "source" and e.value != self.source and e.value is not Select.BLANK:
            self._switch(str(e.value))

    def _sync_sources(self, runs) -> None:
        ids = tuple((r["id"], r["ended_at"] is None) for r in runs)
        if ids == self._run_ids:
            return
        self._run_ids = ids
        opts = [("Agent Log — 최신 실행", "latest"), ("Audit Log", "audit")]
        for r in runs:
            st = r["exit_status"] if r["ended_at"] else "running"
            pin = f" {r['model']}/{r['effort']}" if r["model"] else ""   # the CLI model ID and effort it ran with
            what = f"Issue #{r['batch']}" if self.maint else f"{r['shard']}_{r['batch']}"
            opts.append((f"#{r['id']} {what} {r['kind']}{pin} {_hhmm(r['started_at'])} exit={st}",
                         f"run:{r['id']}"))
        sel = self.query_one("#source", Select)
        with sel.prevent(Select.Changed):
            sel.set_options(opts)
            sel.value = self.source if any(o[1] == self.source for o in opts) else "latest"

    def _emit(self, line: str) -> None:
        log = self.log_w
        if self.raw:
            log.write(line)
        else:
            for out in render_line(line, self._announced):
                log.write(out)

    def _pump_log(self, runs, st) -> None:
        run = self._run(runs)
        if self.source == "audit":     # live only while some Run of this Line is actually still running
            self.live, key = any(r["ended_at"] is None for r in runs), ("audit", None)
        else:
            self.live, key = run is not None and run["ended_at"] is None, (self.source, run["id"] if run else None)
        if key != self._view_key:           # another log: Auto-scroll starts ON
            self._view_key = key
            self._set_follow(True)
        btn = self.query_one("#follow", Button)
        btn.display = self.live
        self.query_one("#raw", Button).display = self.source != "audit"
        log = self.log_w
        if self.source == "audit":
            for ev in self.app.store.line_events(self.model, self.method, self.audit_seen):
                self.audit_seen = ev["id"]
                log.write(f"{_hhmm(ev['ts'])} {ev['level'].upper():5} {redact(ev['msg'])}")
            return
        path = run["log_file"] if run else None
        if path != self._shown_path:        # new latest run (or none yet): follow it from its start
            self._shown_path = path
            self.tail, self._announced = LogTail(path), set()
            if path and self.source == "latest":
                log.clear()
        for line in self.tail.read():
            self._emit(line)

    # --- view ---
    def refresh_view(self) -> None:
        st = self._status()
        reg = pin_view(self.app.store, self.app.cfg, self.model, self.method)   # recorded run or the batch Stage's profile
        meta = detail_meta(st, reg, self.model)
        runs = self._runs()
        if runs:   # the latest batch's runs only; usage is secondary and must never break the view
            try:
                pricing = (self.app.cfg.get("pricing") or {}).get(runs[0]["model"] or "")
                meta += "\n" + usage_text([r for r in runs if r["batch_id"] == runs[0]["batch_id"]], pricing)
            except Exception:   # noqa: BLE001
                pass
        self.query_one("#meta", Static).update(Text(meta))
        d = self.query_one("#drain", Button)
        d.label = "Cancel Drain" if st["line_drain"] else "Drain"
        d.disabled = not (st["can_drain"] or st["line_drain"])
        schedule = (self.app.store.drain_schedule(f"batch:{st['batch_id']}")
                    if st["batch_id"] is not None and not self.maint else None)
        schedule_select = self.query_one("#drain-time", Select)
        schedule_button = self.query_one("#schedule-drain", Button)
        schedule_button.label = "Cancel" if schedule else "Schedule"
        schedule_button.disabled = self.maint or ((st["batch_id"] is None or st["state"] == "CLEARING")
                                                  and schedule is None)
        schedule_select.display = not self.maint
        schedule_button.display = not self.maint
        schedule_select.disabled = (self.maint or st["batch_id"] is None or st["state"] == "CLEARING"
                                    or schedule is not None)
        if schedule is not None:
            hour = f"{time.localtime(schedule['due_at']).tm_hour:02d}"
            with schedule_select.prevent(Select.Changed):
                schedule_select.value = hour
        info = detail_header(st, reg, self.model)
        if st.get("batch_id") is not None:
            info = f"#{st['batch_id']} {info}"
        if schedule is not None:
            info += f"\nDrain scheduled for batch #{schedule['batch_id']}: {scheduled_at(schedule['due_at'])}"
        self.query_one("#info", Static).update(Text(info))
        self.query_one("#stop", Button).disabled = not st["can_stop"]
        self.query_one("#retry", Button).disabled = not st["can_retry"]
        self.query_one("#clear", Button).disabled = not st["can_clear"]
        runs = self._runs()
        self._sync_sources(runs)
        self._pump_log(runs, st)
        self.call_after_refresh(self._fit_line_controls)

    def on_button_pressed(self, e: Button.Pressed) -> None:
        e.stop()
        store, m, me = self.app.store, self.model, self.method
        if e.button.id == "back":
            self.action_back()
        elif e.button.id == "follow":
            self._set_follow(not self.log_w.auto_scroll)
        elif e.button.id == "raw":
            self.raw = not self.raw
            e.button.label = "Readable Log" if self.raw else "Raw Log"
            self._reload()
        elif e.button.id == "drain":
            on = not self._status()["line_drain"] if self.maint else not bool(store.line(m, me)["drain"])
            control.set_drain(store, m, me, on, cfg=self.app.cfg)
        elif e.button.id == "schedule-drain":
            st = self._status()
            if self.maint or st["batch_id"] is None:
                return
            target = f"batch:{st['batch_id']}"
            existing = store.drain_schedule(target)
            if existing is not None:
                if control.cancel_drain_schedule(store, target):
                    self.notify("Drain 예약을 취소했습니다. 현재 Drain 상태는 유지됩니다.")
            else:
                hour = self.query_one("#drain-time", Select).value
                if hour is Select.BLANK:
                    return self.notify("예약 시간을 선택하세요.", severity="warning")
                ok, msg = control.schedule_batch_drain(store, m, me, st["batch_id"], str(hour))
                if not ok:
                    self.notify(msg, severity="warning")
        elif e.button.id == "retry":
            if self.maint:   # pinned to the Issue/execution on screen: a stale screen retries nothing else
                st = self._status()
                if not control.retry_maintainer(store, st["issue_number"], st["batch_id"]):
                    self.notify("재시도할 Maintainer 작업이 화면과 달라졌습니다 (화면을 새로 고치세요).", severity="warning")
            else:
                if not control.retry(store, m, me, cfg=self.app.cfg):
                    self.notify("재시도할 배치가 현재 상태와 다릅니다.", severity="warning")
        elif e.button.id == "stop":
            what = "Maintainer의 현재 실행(worktree·PR·Issue·세션·로그 보존, 다른 라인/Stage 2는 영향 없음)" if self.maint \
                else f"{m} / {control.method_label(me)} 라인의 AI 실행"
            bid = self._status()["batch_id"] if self.maint else None
            self.app.push_screen(Confirm(f"{what}을 즉시 중지합니다."), lambda yes, b=bid: self._stopped(yes, b))

        elif e.button.id == "clear":
            st = self._status()
            if st["batch_id"] is None:
                return
            pr = f"PR #{st['pr']}" if st["pr"] else "PR 없음 (소유 브랜치의 PR은 정리 시 조회)"
            if self.maint:
                issue = st["issue_number"]
                return self.app.push_screen(Confirm(
                    f"[b]Clear[/b] — Maintainer의 현재 실행 시도를 포기합니다.\n"
                    f"producer: {m} · urgent Issue #{issue} · batch id {st['batch_id']} · {pr}\n"
                    "AI를 중지하고 소유 worktree·로컬 브랜치·실행 상태/이력을 삭제합니다. 소유가 확인된 열린 PR은 머지 없이 닫고 "
                    "원격 브랜치도 삭제합니다. 소유권이 불확실하거나 머지된 PR이 있으면 삭제하지 않고 보존합니다. "
                    "urgent Issue·공통 결함 기록과 원 배치의 PAUSED 상태는 그대로 두며, Issue는 HELD가 되어 Retry 전에는 "
                    "자동으로 다시 시작되지 않습니다."),
                    lambda yes, bid=st["batch_id"], n=issue: self._cleared(yes, bid, n))
            self.app.push_screen(Confirm(
                f"[b]Clear[/b] — 미완료 배치를 포기합니다.\n"
                f"producer: {m} · method: {control.method_label(me)} · batch: {st['batch']} (id {st['batch_id']}) · {pr}\n"
                "AI를 중지하고 커밋되지 않은 변경, 소유 worktree·로컬 브랜치·실행 상태/이력·실행 파일을 삭제합니다. "
                "소유가 확인된 열린 PR은 머지 없이 닫고, 안전이 확인된 소유 원격 브랜치도 삭제합니다. "
                "머지된 PR이 있으면 포기하지 않고 정상 정리 경로로 넘깁니다."),
                lambda yes, bid=st["batch_id"]: self._cleared(yes, bid))

    def _stopped(self, yes: bool | None, batch_id: int | None = None) -> None:
        if not yes:
            return
        if self.maint:   # pinned to the execution shown when Stop was pressed
            if batch_id is None or not control.stop_maintainer(self.app.store, self.model, batch_id):
                self.notify("중지할 Maintainer 실행이 화면과 달라졌습니다 (화면을 새로 고치세요).", severity="warning")
            return
        control.stop_line(self.app.store, self.model, self.method, cfg=self.app.cfg)

    def _cleared(self, yes: bool | None, batch_id: int, issue_number: int | None = None) -> None:
        if yes:
            ok, msg = control.request_clear(self.app.store, self.model, self.method, batch_id, issue_number,
                                            cfg=self.app.cfg)
            self.notify("Clear 요청됨 — 정리 진행 중" if ok else msg, severity="information" if ok else "error")


class WarRoom(App):
    TITLE = "WAR ROOM / TYPEWRITER"
    CSS = """
    Confirm { align: center middle; }
    #confirm { width: 60; height: auto; padding: 0 2; border: thick $error; background: $surface; }
    #confirm > Horizontal { height: auto; align-horizontal: center; margin-top: 1; }
    #banner, #drain-note { height: auto; }
    #banner { color: $error; }
    #drain-note { color: $warning; }
    #controls, #line-controls { height: auto; }
    #controls > Button { width: 13; min-width: 13; max-width: 13; }   /* 13, not 14: room for "Stage - Refine"; "Drain All" (9) + line-pad 2 still fits */
    #line-controls > Button { min-width: 8; width: auto; }
    #controls.narrow { layout: grid; grid-size: 3; grid-rows: auto; }
    #line-controls.narrow { layout: grid; grid-rows: auto; }
    #columns { height: 1fr; margin-top: 1; }
    #board { height: auto; width: auto; grid-gutter: 0; grid-rows: auto; }
    #board-footer { height: 1; padding: 0 1; }
    .coltitle { text-style: bold; color: $accent; width: 100%; text-align: center; padding-bottom: 1; }   /* margin would shrink the auto grid row to 0 */
    .card { border: round $primary; height: 7; padding: 0 1; margin: 0 1; }
    .card:focus { border: heavy $accent; }
    .card.ERROR, .card.PAUSED { border: round $error; }
    .card.COMPLETE { border: round $success; }
    .card.empty { border: round #444444; color: #777777; }
    .card.empty:focus { border: round #888888; }
    .card.ERROR:focus, .card.PAUSED:focus, .card.COMPLETE:focus { border: heavy $accent; }
    #board Stage2Card, #board RefineCard, #board DropCard { height: auto; min-height: 7; }   /* beats `.card { height: 7 }` */
    .spacer { height: 1; }
    .card.ghost { visibility: hidden; }
    #info { border: round $accent; padding: 0 1; height: auto; }
    RichLog { border: round $primary; height: 1fr; }
    """
    BINDINGS = [("q", "quit", "Quit"),
                Binding("S", "stop_all", "Stop All"),
                ("r", "reload_config", "설정 리로드"),
                ("left", "control_move(-1)", ""), ("right", "control_move(1)", ""),
                Binding("tab", "switch_region", "", priority=True),
                Binding("shift+tab", "switch_region", "", show=False, priority=True)]

    def __init__(self):
        super().__init__()
        self.paths = Paths()
        self.paths.ensure()
        self.cfg = load_config(self.paths)
        self.store = Store(self.paths.db)
        self._t0 = time.monotonic()
        self._supervisor_state, self._supervisor_error = ensure_supervisor(self.paths)
        self._supervisor_retry_at = self._t0 + SUPERVISOR_RETRY_COOLDOWN_SECONDS
        self._supervisor_recovery_running = False
        self._auth: dict | None = None
        self._reload_token: str | None = None
        self._reload_fail = ""
        self.models = ordered_models(self.cfg)   # board order: adapter label, never config order

    @property
    def stage2_capable(self) -> set:
        """Claude / Codex columns that can run Stage 2."""
        return set(stage2_models(self.cfg))

    @property
    def refine_capable(self) -> set:
        """Claude / Codex columns that can own the single shared refinement queue."""
        return set(refine_models(self.cfg))

    def _line_keys(self):
        """Every production Line on the Board; also shared with scheduled Drain All execution."""
        return control.board_line_keys(self.store, self.cfg)

    def _lines(self):
        """Columns come from the registry (+ live models that still own history); retired Lines (#9933) are not shown."""
        known = set(self.models)
        extra = sorted({ln["model"] for ln in self.store.lines() if not control.retired(ln, self.cfg)} - known)
        return self.models + extra

    def compose(self) -> ComposeResult:
        reg = registry(self.cfg)
        kinds = adapters(self.cfg)
        first = "codex" if "codex" in kinds else kinds[0] if kinds else "claude"   # Codex preselected; Claude stays listed first
        yield Header()
        with Horizontal(id="controls"):
            adapter_options = [(Text("Claude", style="#ffa500") if a == "claude" else adapter_label(a), a)
                               for a in kinds]
            yield Select(adapter_options,
                         value=first, allow_blank=False, id="adapter")
            # Only shown when one CLI/Adapter hosts several logical models: never guess which one to start.
            initial_models = self._model_options(first)
            yield Select(initial_models, allow_blank=False, id="model")
            initial_model_id = initial_models[0][1] if initial_models else None
            method_options = self._method_options(first, initial_model_id)
            yield Select(method_options, value=method_options[0][1] if method_options else Select.BLANK,
                         allow_blank=not method_options, id="method")
            yield Select([("Single", "single"), ("Continuous", "continuous")],
                         value="single", allow_blank=False, id="mode")
            yield Button("Start", id="start", variant="success")
            yield Button("Drain All", id="drain-all")
            yield Select(SCHEDULE_HOURS, value=DEFAULT_SCHEDULE_HOUR, allow_blank=False, id="drain-all-time")
            yield Button("Schedule", id="schedule-all")
        with HorizontalScroll(id="columns"):
            # Fixed columns: Claude, Codex (board order), then the Maintainer as the third; any further model after it.
            # Row 1: Stage 2 in the column of the model that really runs it, and the Maintainer. Row 2: the one
            # Refinement card, spanning the Claude and Codex columns.
            lines = self._lines()
            columns = lines[:2] + ([MAINTAINER_COLUMN] if self.models else []) + lines[2:]
            board = Grid(id="board")
            board.styles.grid_size_columns = max(len(columns), 1)
            board.styles.grid_columns = str(BOARD_COLUMN_W)
            with board:
                for model in columns:
                    title = "Maintainer" if model == MAINTAINER_COLUMN else registry(self.cfg).get(model, {}).get("label", model)
                    yield Static(model_title(title), classes="coltitle", id=f"title-{model}")
                for model in columns:
                    if model == MAINTAINER_COLUMN:
                        yield MaintainerCard(control.maintainer_id(self.cfg) or self.models[0])
                    elif model in self.stage2_capable:
                        yield Stage2Card(model)
                    else:
                        yield Static("", classes="spacer")
                refine = [model for model in lines[:2] if model in self.refine_capable]
                has_maint = MAINTAINER_COLUMN in columns
                if refine:
                    for card in (RefineCard, DropCard):
                        yield card(refine[0], span=len(refine))
                        for column in columns[len(refine):]:
                            # The Recovery card: the cell directly below the Maintainer card (its column, the next row).
                            if has_maint and column == MAINTAINER_COLUMN and card.ROW == RecoveryCard.ROW:
                                yield RecoveryCard()
                            else:
                                yield Static("", classes="spacer")
                elif has_maint:
                    for column in columns:
                        yield RecoveryCard() if column == MAINTAINER_COLUMN else Static("", classes="spacer")
        yield Static(id="banner")
        yield Static(id="drain-note")
        yield BoardFooter(show_command_palette=False)

    def action_reload_config(self) -> None:
        """r: ask the Supervisor to re-read config.json; the answer arrives through the shared DB (refresh_view)."""
        if self.screen is not self.screen_stack[0]:
            return
        if not control.supervisor_alive(self.store):
            return self.notify("Supervisor heartbeat가 지연되어 설정 리로드를 요청하지 않았습니다. 상단 상태 안내를 확인하세요.",
                               severity="warning")
        self._reload_token = control.request_reload(self.store)
        self.notify("설정 리로드를 요청했습니다.")

    def _finish_supervisor_recovery(self, state: str, error: str | None) -> None:
        self._supervisor_recovery_running = False
        self._supervisor_state, self._supervisor_error = state, error
        self._supervisor_retry_at = time.monotonic() + SUPERVISOR_RETRY_COOLDOWN_SECONDS
        self.refresh_view()

    def _recover_supervisor(self) -> None:
        try:
            state, error = ensure_supervisor(self.paths)
        except Exception as exc:  # keep a launcher failure visible instead of ending the TUI worker
            state, error = "failed", f"{type(exc).__name__}: {exc}"
        self.call_from_thread(self._finish_supervisor_recovery, state, error)

    def _poll_reload(self) -> None:
        res = control.reload_result(self.store)
        if res is None or res[0] != self._reload_token:
            return
        self._reload_token = None
        token, ok, msg = res
        self._reload_fail = "" if ok else msg
        if not ok:
            return self.notify(msg, severity="error")
        try:   # the Supervisor accepted it, so the TUI's own copy follows (columns need a TUI restart)
            self.cfg = load_config(self.paths)
        except (OSError, ValueError):
            return
        if ordered_models(self.cfg) != self.models:
            msg += " — 새 열은 TUI를 다시 열면 표시됩니다."
        self.notify(msg)

    def action_switch_region(self) -> None:
        """Tab: top control bar  <->  Line cards. Arrows move inside either one."""
        if self.screen is not self.screen_stack[0]:
            raise SkipAction()          # Detail/Settings/Confirm keep their own Tab
        if in_open_select(self.focused):
            return
        mem = self.__dict__.setdefault("_region_memory", {})
        switch_region(self.screen, self.focused,
                      {"controls": lambda w: any(a.id == "controls" for a in w.ancestors_with_self),
                       "cards": lambda w: isinstance(w, Card)},
                      mem,
                      {"controls": lambda: self.query_one("#start"), "cards": lambda: next((c for c in self.query(Card) if c.can_focus), None)})

    def action_control_move(self, step: int) -> None:
        """Left/Right move between the top-bar controls like Shift+Tab/Tab (up/down stay with an open Select)."""
        focused = self.focused
        if focused is None or not any(a.id == "controls" for a in focused.ancestors):
            return
        if isinstance(focused, Select) and focused.expanded:
            return
        order = [w for w in self.query_one("#controls").children if w.display and w.focusable]
        if focused in order:
            order[(order.index(focused) + step) % len(order)].focus()

    def _model_options(self, adapter: str):
        reg = registry(self.cfg)
        return [(f"{reg[pid]['label']} ({pid})", pid) for pid in ordered_models(self.cfg)
                if reg[pid]["adapter"] == adapter]

    def _method_options(self, adapter: str, model: str | None = None):
        """Stage 2 and the refinement line on Claude/Codex models."""
        opts = []
        if adapter in STAGE2_ADAPTERS:
            opts.append(("Stage 2", STAGE2_METHOD))
        if model in refine_models(self.cfg):
            opts.append((control.REFINE_OPTION_LABEL, STAGE3_METHOD))
            opts.append((control.DROP_LABEL, DROP_METHOD))
        return opts

    def _sync_method_select(self, adapter: str, model: str | None = None) -> None:
        """Offer Refinement only for an eligible model; stale choices fall back to the first offered stage."""
        sel = self.query_one("#method", Select)
        cur = sel.value
        opts = self._method_options(adapter, model)
        with sel.prevent(Select.Changed):
            sel.set_options(opts)
            if opts:
                sel.value = cur if any(v == cur for _, v in opts) else opts[0][1]
        labels = [label for label, _ in self._method_options("claude")]
        if refine_models(self.cfg):
            labels.append(control.REFINE_OPTION_LABEL)
        sel.styles.width = select_width(labels, chrome=SELECT_CHROME_TIGHT)
        self._fit_controls()

    def _selected_model(self) -> str | None:
        """The logical model a Start applies to: the model Select, or the adapter's only model."""
        sel = self.query_one("#model", Select)
        return None if sel.value is Select.BLANK else str(sel.value)

    def _sync_model_select(self, adapter: str) -> None:
        sel = self.query_one("#model", Select)
        opts = self._model_options(adapter)
        sel.set_options(opts)
        sel.display = len(opts) > 1
        sel.styles.width = select_width((label for label, _ in opts), chrome=SELECT_CHROME_TIGHT)
        self._fit_controls()
        self.call_after_refresh(self._fit_controls)

    def _size_selects(self) -> None:
        """Static top-bar Selects get a width from their longest label (no mid-word wrap)."""
        tight = {"adapter", "method"}   # Model is sized in _sync_model_select
        for sid, labels in (("adapter", [adapter_label(a) for a in adapters(self.cfg)]),
                            ("method", [label for label, _ in self._method_options("claude")] +
                             ([control.REFINE_OPTION_LABEL] if refine_models(self.cfg) else [])),
                            ("mode", ["Single", "Continuous"]),
                            ("drain-all-time", [label for label, _ in SCHEDULE_HOURS])):
            self.query_one(f"#{sid}", Select).styles.width = select_width(
                labels, chrome=SELECT_CHROME_TIGHT if sid in tight else SELECT_CHROME)

    @staticmethod
    def _declared_width(w) -> int:
        width = w.styles.width
        if width is not None and width.unit == Unit.CELLS:
            return int(width.value)
        return w.outer_size.width or 0

    def _fit_controls(self) -> None:
        """One row when it fits; otherwise a grid, so no control is ever clipped."""
        c = self.query_one("#controls")
        c.remove_class("narrow")
        # Declared widths, not outer_size: that is the previous layout and is stale right after a Select changes.
        widths = [self._declared_width(w) for w in c.children if w.display]
        if sum(widths) > self.size.width - 2:
            # Equal grid cells, each wide enough for the widest control (inline Select widths beat CSS).
            c.styles.grid_size_columns = control_columns(widths, self.size.width - 2)
            c.add_class("narrow")

    def on_resize(self, event) -> None:
        self.call_after_refresh(self._fit_controls)

    def on_mount(self) -> None:
        self.set_interval(1.0, self.refresh_view)
        self.run_worker(self.check_auth, thread=True)
        self._size_selects()
        adapter = str(self.query_one("#adapter", Select).value)
        self._sync_model_select(adapter)
        self._sync_method_select(adapter, self._selected_model())
        self.refresh_view()

    def on_select_changed(self, e: Select.Changed) -> None:
        if e.select.id == "adapter" and e.value is not Select.BLANK:
            self._sync_model_select(str(e.value))
            self._sync_method_select(str(e.value), self._selected_model())
        elif e.select.id == "model" and e.value is not Select.BLANK:
            self._sync_method_select(str(self.query_one("#adapter", Select).value), str(e.value))

    def check_auth(self) -> None:
        from .shell import Runner
        env = auth.build_env(dict(os.environ), self.paths.gh_config,
                             self.cfg["git_name"], self.cfg["git_email"])
        self._auth = auth.diagnose(Runner(), env, self.cfg["repo"], self.cfg["expected_account"])

    def refresh_view(self) -> None:
        store = self.store
        self._poll_reload()
        root = self.screen_stack[0]   # the board, even while Batch Detail is on top
        alive = control.supervisor_alive(store)
        from .restart_controller import has_pending_restart
        # A STOPPING instance is a restart in progress even when its request was withdrawn meanwhile: it submits no work.
        restart_pending = (has_pending_restart(self.paths)
                           or (store.restart_phase() or {}).get("phase") == "STOPPING")
        now = time.monotonic()
        restart_due = restart_pending
        missing_due = (not alive and
                       (now - self._t0 >= SUPERVISOR_STARTUP_GRACE_SECONDS or self._supervisor_error is not None))
        if ((restart_due or missing_due) and now >= self._supervisor_retry_at
                and not self._supervisor_recovery_running):
            self._supervisor_recovery_running = True
            self._supervisor_state, self._supervisor_error = "starting", None
            self.run_worker(self._recover_supervisor, thread=True, exit_on_error=False)
        elif alive:
            self._supervisor_state, self._supervisor_error = "running", None
        statuses = {}
        for model, me in self._line_keys():
            st = statuses[(model, me)] = control.line_status(store, model, me)
            if me in (STAGE2_METHOD, *REFINE_METHODS):
                continue   # Stage 2/3 lines remain independent; each Board role card is shared
            try:
                card = root.query_one(f"#card-{model}-{me}", Card)
            except Exception:
                continue
            card.update(card_text(st))
            card.set_classes("card " + (st["state"] if st["batch"] else "empty"))
        for card in root.query(Stage2Card):   # every Claude/Codex column shows its own Stage 2 Line (idle: empty card)
            st = statuses.get((card.column, STAGE2_METHOD)) or control.line_status(store, card.column, STAGE2_METHOD)
            label = adapter_label(registry(self.cfg).get(card.column, {}).get("adapter", ""))
            card.owner_model = card.column
            card.show(Text(card_text({**st, "display_owner": label})),
                      "card " + (st["state"] if st["batch"] else "empty"), True)
        for line in REFINE_METHODS:   # Refinement, then Drop (#10171): each a shared card across the Claude/Codex columns
            line_statuses = {model: statuses.get((model, line)) or control.line_status(store, model, line)
                             for model in self.refine_capable}
            owner = refine_display_model(store, self.cfg, line_statuses, line)
            if not owner:
                continue
            st = line_statuses[owner]
            owner_label = adapter_label(registry(self.cfg)[owner]["adapter"])
            for card in root.query(RefineCard):
                if card.LINE != line:
                    continue
                card.owner_model = owner
                card.show(Text(card_text({**st, "display_owner": owner_label}, card.text_width)),
                          "card " + (st["state"] if st["batch"] else "empty"), True)
        maint = control.maintainer_card(store, self.cfg)   # the one rule the web Board uses too
        has_maint_card = bool(list(root.query("#card-maintainer")))
        if has_maint_card:
            mc = root.query_one("#card-maintainer", MaintainerCard)
            mc.update(Text(maintainer_card_text(maint)))   # hold reasons may hold [brackets]: text, never markup
            mc.set_classes("card " + {"IDLE": "empty", "WORKING": "PRODUCING", "COMING": "WAITING_REVIEW", "ERROR": "ERROR",
                                       "WAITING": "WAITING_REVIEW"}[maint["state"]])
        for rc in root.query(RecoveryCard):
            rec = control.recovery_card(store, self.cfg, _watchdog_record(self.paths))
            rc.update(Text(recovery_card_text(rec)))
            rc.set_classes("card " + {"IDLE": "empty", "WORKING": "PRODUCING", "TRACKING": "WAITING_REVIEW",
                                      "WAITING_OWNER": "PAUSED", "ERROR": "ERROR"}[rec["state"]])
        drain_schedule = store.drain_schedule("all")
        schedule_select = root.query_one("#drain-all-time", Select)
        schedule_button = root.query_one("#schedule-all", Button)
        schedule_button.label = "Cancel" if drain_schedule else "Schedule"
        schedule_select.disabled = drain_schedule is not None
        if drain_schedule is not None:
            hour = f"{time.localtime(drain_schedule['due_at']).tm_hour:02d}"
            with schedule_select.prevent(Select.Changed):
                schedule_select.value = hour
        # The Maintainer's progress (Issue #1555) lives in its Board card (Issue #1684); only a Board without that card
        # (no registered model) keeps the urgent Issue note here.
        urgent = control.urgent_line(store, self.cfg) if not has_maint_card else ""
        yellow = [urgent] if urgent else []
        if drain_schedule is not None:
            yellow.append(f"Drain All scheduled: {scheduled_at(drain_schedule['due_at'])}")
        root.query_one("#drain-note", Static).update(Text(" │ ".join(yellow)))   # Text: hold reasons may hold [brackets], never markup
        root.query_one("#drain-note", Static).display = bool(yellow)
        # Only auth/model problems surface on the board.
        a, notes = self._auth, []
        if a is not None and a.get("transient"):
            notes += ["! GitHub 조회 복구 대기: " + a["transient"]]
        elif a is not None and not a["ok"]:
            notes += ["! GitHub 인증: " + "; ".join(a["problems"])]
        notes += [f"! {s['model']}/{control.method_label(s['method'])} BLOCKED: {s['blocked']}"
                  for s in statuses.values() if s["blocked"]]
        if self._reload_fail:
            notes.append(f"! {self._reload_fail}")
        if notice := retired_notice(self.cfg):
            notes.append(f"! {notice}")
        if self._supervisor_error:
            retry_in = max(self._supervisor_retry_at - now, 0)
            notes.append(f"! Supervisor 자동 재기동 실패: {self._supervisor_error} "
                         f"({retry_in:.0f}초 후 재시도)")

        banner = root.query_one("#banner", Static)
        banner.update("\n".join(notes))
        banner.display = bool(notes)

    def on_button_pressed(self, e: Button.Pressed) -> None:
        if e.button.id == "start":
            model, me = self._selected_model(), self.query_one("#method", Select).value
            if model is None or me is Select.BLANK:
                return self.notify("모델과 Method를 선택하세요.", severity="warning")
            ok, msg = control.start(self.store, model, str(me),
                                    str(self.query_one("#mode", Select).value), cfg=self.cfg)
            if not ok:
                self.notify(msg, severity="warning")
        elif e.button.id == "drain-all":
            control.drain_all(self.store, self._line_keys())

        elif e.button.id == "schedule-all":
            existing = self.store.drain_schedule("all")
            if existing is not None:
                if control.cancel_drain_schedule(self.store, "all"):
                    self.notify("Drain All 예약을 취소했습니다. 현재 Drain 상태는 유지됩니다.")
            else:
                hour = self.query_one("#drain-all-time", Select).value
                if hour is Select.BLANK:
                    return self.notify("예약 시간을 선택하세요.", severity="warning")
                ok, msg = control.schedule_drain_all(self.store, str(hour))
                if not ok:
                    self.notify(msg, severity="warning")

    def action_stop_all(self) -> None:
        """Shift+S on Board or Detail: require confirmation before stopping every production Line."""
        if self.screen is not self.screen_stack[0] and not isinstance(self.screen, LineDetail):
            return
        if in_open_select(self.focused) or any(select.expanded for select in self.screen.query(Select)):
            return
        if not control.can_stop_all(self.store, control.board_line_keys(self.store, self.cfg)):
            return self.notify("중지할 생산 작업이 없습니다.", severity="warning")
        self.push_screen(Confirm(
            "모든 생산 Line의 AI 실행을 즉시 중지합니다. 현재 Batch Detail뿐 아니라 전체 Board의 생산 Line이 대상입니다."),
            self._stopped_all)

    def _stopped_all(self, yes: bool | None) -> None:
        if yes:
            control.stop_all(self.store)


def main() -> None:
    try:
        check_runtime_root()
    except RootError as e:
        raise SystemExit(f"[war] 시작 거부: {e}")
    WarRoom().run()


if __name__ == "__main__":
    main()
