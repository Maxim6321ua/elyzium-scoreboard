import re
import time

from endstone import Player
from endstone.command import Command, CommandSender
from endstone.event import PlayerJoinEvent, PlayerQuitEvent, event_handler
from endstone.plugin import Plugin
from endstone.scoreboard import Criteria, DisplaySlot, ObjectiveSortOrder
from .i18n import T, lang_of, tr  # noqa: F401

__all__ = ["ScoreboardPlugin"]


def pid(player: Player) -> str:
    return player.xuid or str(player.unique_id)


_COLOR = re.compile("§.")
# Visible width of one sidebar row. The trial client draws its own «Фріал»
# mark on the rank row, so the rank itself has to stay shorter than the row.
_RANK_VISIBLE = 18
# Rows that vanish when their variable renders empty.
_OPTIONAL_ROWS = {"{trial}", "{rank_line2}", "{rank_line3}"}


def visible_len(text: str) -> int:
    return len(_COLOR.sub("", text))


def wrap_visible(text: str, limit: int) -> list[str]:
    """Split colored text into rows of at most `limit` visible characters.
    Prefers breaking at spaces; the active color code is carried to the next row."""
    if visible_len(text) <= limit:
        return [text]
    parts: list[str] = []
    row: list[str] = []   # pieces of the current row (chars and color codes)
    color = "§r"          # active color code
    seen = 0              # visible chars in the current row
    space_at = -1         # index in `row` of the last visible space
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "§" and i + 1 < len(text):
            code = text[i : i + 2]
            row.append(code)
            color = code
            i += 2
            continue
        if seen == limit:
            if space_at > 0:
                head, tail = row[:space_at], row[space_at + 1 :]
            else:
                head, tail = row, []
            parts.append("".join(head))
            row = [color] + tail
            seen = sum(1 for piece in tail if len(piece) == 1)
            space_at = -1
        row.append(ch)
        seen += 1
        if ch == " ":
            space_at = len(row) - 1
        i += 1
    if row:
        parts.append("".join(row))
    return parts


def trim_visible(text: str, limit: int) -> str:
    if visible_len(text) <= limit:
        return text
    out: list[str] = []
    seen = 0
    index = 0
    while index < len(text) and seen < limit:
        if text[index] == "§" and index + 1 < len(text):
            out.append(text[index : index + 2])
            index += 2
            continue
        out.append(text[index])
        seen += 1
        index += 1
    return "".join(out)


def format_remaining(seconds: int, lang: str = "uk") -> str:
    days, rest = divmod(max(0, seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    d, h, m = ("д", "г", "хв") if lang == "uk" else ("d", "h", "m")
    if days:
        return f"{days}{d} {hours}{h}"
    if hours:
        return f"{hours}{h} {minutes}{m}"
    return f"{max(minutes, 1)}{m}"


# Board for non-Ukrainian clients (config.toml lines_en overrides it).
LINES_EN = [
    "§7Name: §f{name}",
    "§7Rank:",
    "{rank_line}",
    "{rank_line2}",
    "{rank_line3}",
    "{trial}",
    "§7Time left: §f{expires}",
    "",
    "§f\ue300 §fIron: §7{iron}",
    "§f\ue301 §6Gold: §e{gold}",
    "§f\ue302 §bDiamonds: §3{diamond}",
    "",
    "§7Online: §a{online}§7/§a{max}",
    "§7Ping: §a{ping} ms",
    "§7TPS: §a{tps}",
]


class ScoreboardPlugin(Plugin):
    prefix = "Scoreboard"
    api_version = "0.11"
    soft_depend = ["ranks", "economy"]

    commands = {
        "sidebar": {
            "description": "ely.cmd.sidebar",
            "usages": ["/sidebar"],
            "aliases": ["sb"],
            "permissions": ["scoreboard.use"],
        }
    }

    permissions = {"scoreboard.use": {"description": "Керування своїм скорбордом", "default": True}}

    def on_enable(self) -> None:
        self.save_default_config()
        cfg = self.config
        self.title = str(cfg.get("title", "§l§6SERVER"))
        self.templates = [str(x) for x in (cfg.get("lines") or [])]
        self.templates_en = [str(x) for x in (cfg.get("lines_en") or LINES_EN)]
        self.forever = str(cfg.get("expires_forever", "назавжди"))
        self.none = str(cfg.get("expires_none", "-"))
        self.show_trial = bool(cfg.get("show_trial", True))
        self.trial_mark = str(cfg.get("trial_mark", "§eФріал"))
        self.trial_mark_en = str(cfg.get("trial_mark_en", "§eTrial"))
        interval = max(5, int(cfg.get("update_ticks", 20)))
        self.states: dict[str, dict] = {}
        self.hidden: set[str] = set()
        self.register_events(self)
        self.get_command("sidebar").executor = self
        self.server.scheduler.run_task(self, self._tick, delay=20, period=interval)

    def on_disable(self) -> None:
        self.server.scheduler.cancel_tasks(self)
        self.states.clear()

    # ---- data sources ----

    def _plugin(self, name: str):
        try:
            plugin = self.server.plugin_manager.get_plugin(name)
            return plugin if plugin is not None and plugin.is_enabled else None
        except Exception:
            return None

    def _variables(self, player: Player) -> dict[str, str]:
        lang = lang_of(player)
        rank_name, rank_prefix, expires = "-", "-", self.none
        ranks = self._plugin("ranks")
        if ranks is not None:
            try:
                user = ranks.storage.users.get(pid(player))
                group = ranks.ranks.group_of(user) if user else ranks.storage.groups.get(ranks.ranks.default_rank)
                if group is not None:
                    rank_name = group.name
                    rank_prefix = group.prefix or group.name
                if user is not None and user.group_id != ranks.ranks.default_rank:
                    forever = self.forever if lang == "uk" else "forever"
                    expires = forever if user.expires_at is None else format_remaining(user.expires_at - int(time.time()), lang)
            except Exception:
                pass
        # Rank badges are glyphs U+E500..E507 (menu pack, font/glyph_E5.png); the table rows are only 8 px
        # high, so the board uses the compact 8-px copies at U+E508..E50F.
        rank_prefix = "".join(chr(ord(ch) + 8) if 0xE500 <= ord(ch) <= 0xE507 else ch for ch in rank_prefix)
        rank_parts = wrap_visible(f"§r{rank_prefix}" if rank_prefix else "§7-", _RANK_VISIBLE)
        balances = {"iron": 0, "gold": 0, "diamond": 0}
        economy = self._plugin("economy")
        if economy is not None:
            try:
                balances = economy.balances(player)
            except Exception:
                pass
        tps = min(20.0, float(self.server.current_tps))
        return {
            "name": player.name,
            "rank": rank_name,
            "rank_prefix": rank_prefix,
            "rank_line": rank_parts[0],
            "rank_line2": rank_parts[1] if len(rank_parts) > 1 else "",
            "rank_line3": rank_parts[2] if len(rank_parts) > 2 else "",
            "trial": (self.trial_mark if lang == "uk" else self.trial_mark_en) if self.show_trial else "",
            "expires": expires,
            "iron": f"{balances['iron']:,}".replace(",", " "),
            "gold": f"{balances['gold']:,}".replace(",", " "),
            "diamond": f"{balances['diamond']:,}".replace(",", " "),
            "online": str(len(self.server.online_players)),
            "max": str(self.server.max_players),
            "ping": str(player.ping),
            "tps": f"{tps:.1f}",
        }

    # ---- rendering ----

    def _render(self, player: Player) -> dict[str, int]:
        variables = self._variables(player)
        templates = self.templates if lang_of(player) == "uk" else self.templates_en
        count = len(templates)
        lines: dict[str, int] = {}
        for index, template in enumerate(templates):
            try:
                text = template.format(**variables)
            except (KeyError, IndexError, ValueError):
                text = template
            # Optional rows vanish when their variable renders empty.
            if not text:
                if template in _OPTIONAL_ROWS:
                    continue
                text = " "
            # Bedrock rejects scoreboard entries longer than 40 characters.
            # A trailing color keeps duplicate lines unique without eating the text.
            suffix = "§" + "0123456789abcdef"[index % 16]
            entry = text[: 40 - len(suffix)] + suffix
            lines[entry] = count - index  # top line has the highest score
        return lines

    def _create_state(self, player: Player) -> dict:
        board = self.server.create_scoreboard()
        # Assign before any display packet. Endstone drops scoreboard packets
        # until the player owns the board, and the join-sync runs before that
        # ownership is recorded — so set_display must happen afterwards.
        player.scoreboard = board
        objective = board.add_objective("sb", Criteria.DUMMY, " ")
        return {"board": board, "objective": objective, "lines": {}, "shown": False}

    def _update(self, player: Player) -> None:
        key = pid(player)
        state = self.states.get(key)
        if state is None:
            state = self.states[key] = self._create_state(player)
        new = self._render(player)
        old: dict[str, int] = state["lines"]
        board, objective = state["board"], state["objective"]
        for entry in old:
            if entry not in new:
                board.reset_scores(entry)
        for entry, score in new.items():
            if old.get(entry) != score:
                objective.get_score(entry).value = score
        state["lines"] = new
        if not state["shown"]:
            objective.set_display(DisplaySlot.SIDE_BAR, ObjectiveSortOrder.DESCENDING)
            state["shown"] = True

    def _remove(self, player: Player) -> None:
        state = self.states.pop(pid(player), None)
        if state is not None:
            try:
                player.scoreboard = self.server.scoreboard
            except Exception:
                pass

    def _tick(self) -> None:
        for player in self.server.online_players:
            if pid(player) in self.hidden:
                continue
            try:
                self._update(player)
            except Exception as e:  # one broken player must not stop the loop
                self.logger.warning(f"Скорборд {player.name}: {e}")

    # ---- events / command ----

    @event_handler
    def on_quit(self, event: PlayerQuitEvent) -> None:
        self.states.pop(pid(event.player), None)

    def on_command(self, sender: CommandSender, command: Command, args: list[str]) -> bool:
        if not isinstance(sender, Player):
            sender.send_message(tr(sender, 'ely.scoreboard.__init__.on_command.1'))
            return True
        key = pid(sender)
        if key in self.hidden:
            self.hidden.discard(key)
            try:
                self._update(sender)
            except Exception as e:
                self.logger.warning(f"Скорборд {sender.name}: {e}")
            sender.send_message(tr(sender, 'ely.scoreboard.__init__.on_command.2'))
        else:
            self.hidden.add(key)
            self._remove(sender)
            sender.send_message(tr(sender, 'ely.scoreboard.__init__.on_command.3'))
        return True
