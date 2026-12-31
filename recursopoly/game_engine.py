"""Recursopoly game engine.

Pure Python game rules with no Flask (or any web) imports and no file access,
so everything here can be unit-tested on its own. The web layer (app.py)
calls into this module for every rule decision and simply broadcasts the
resulting state; rulesets.py reads the JSON files a game is built from.

Key design points:

* Every tunable number (money, building limits, jail, house rules, pooled
  square behaviour) comes from the game's rule set via ``Game._rule``. The
  engine never hard-codes a value a rule set could define.
* Boards come from JSON property sets. Every :class:`Board` has a
  ``board_id``; a :class:`Game` holds its boards in a dict keyed by that id.
* A player's position is a :class:`Position` of ``(board_id, index)``, so
  Phase 5 train travel can move tokens between boards.
* A :class:`Square` has a ``type`` plus a free-form ``attributes`` dict.
  Ownership is a list of stakes ``[{"player", "percent"}]``: a normal
  property is one stake of 100%. A pooled square has numbered stakes
  ``[{"player", "stake": 1, "percent": 25}, ...]``, each one a separate
  asset that can be sold or traded on its own.
* Turns are a small state machine (:class:`TurnState`). ``AWAITING_DECISION``
  pauses the turn until the active player answers ``Game.pending_decision``.
* Payments go through ``Game._pay``. A player who can't pay runs up a debt
  and must raise money or declare bankruptcy. Money paid to the bank may be
  diverted into a pooled square's pot, as the rule set says.
* A property the lander declines (or can't afford) can be auctioned to
  every player (rule ``auction_enabled``). The auction is an "auction"
  pending decision that anyone still bidding may answer with
  :meth:`Game.bid` or :meth:`Game.pass_auction`; it closes when only the
  top bidder is left or after ``auction_seconds`` without a new bid.
* The engine never writes files. Anything worth logging is queued as a
  :class:`GameEvent` which the caller drains with :meth:`Game.drain_events`.
"""

import copy
import dataclasses
import random
import secrets
import time
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Square types with built-in behaviour. Boards may use any other type name
# too (e.g. "strip_club"); unknown types are labels unless the square is
# pooled ("stakeholder": true) or has a card deck of the same name.
KNOWN_SQUARE_TYPES = (
    "go",
    "property",
    "station",
    "utility",
    "tax",
    "chance",
    "community_chest",
    "jail",
    "free_parking",
    "go_to_jail",
)

# Square types that can be bought outright and charge rent.
OWNABLE_TYPES = ("property", "station", "utility")

# Card effects understood by Game._apply_card (see cards/chance.txt).
CARD_EFFECTS = (
    "move_to",
    "move_by",
    "move_to_nearest",
    "collect",
    "pay",
    "collect_from_each",
    "pay_each",
    "repairs",
    "go_to_jail",
    "get_out_of_jail_free",
)

# Join codes avoid characters that are easily confused (O/0, I/1).
JOIN_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

# Token colours, assigned in join order (cycled if max_players is larger).
PLAYER_COLOURS = (
    "#e6194b",  # red
    "#3cb44b",  # green
    "#4363d8",  # blue
    "#f58231",  # orange
    "#911eb4",  # purple
    "#42d4f4",  # cyan
    "#f032e6",  # magenta
    "#9a6324",  # brown
)

MAX_NAME_LENGTH = 20
MAX_LOG_LINES = 200
# How many card-triggered moves can chain in one turn (e.g. "go back three
# spaces" onto another card square).
MAX_CARD_CHAIN = 3


class GameStatus:
    LOBBY = "lobby"
    IN_PROGRESS = "in_progress"
    ENDED = "ended"


class TurnState:
    """States of the active player's turn."""

    WAITING_TO_ROLL = "waiting_to_roll"
    # The active player must answer Game.pending_decision (buy or decline,
    # buy a stake, pay a debt or go bankrupt, ...) before the turn continues.
    AWAITING_DECISION = "awaiting_decision"
    TURN_OVER = "turn_over"


class GameError(Exception):
    """A rule was broken. ``code`` is machine-readable, str(err) is for humans."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def money(amount):
    return f"£{amount}"


def _same(a, b):
    return (a or "").lower() == (b or "").lower()


# ---------------------------------------------------------------------------
# Board
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Position:
    """Where a token is: which board, and which square on that board."""

    board_id: int
    index: int

    def to_dict(self):
        return {"board_id": self.board_id, "index": self.index}


@dataclass
class Square:
    index: int
    name: str
    type: str
    # Everything else from the board file (group, price, rent, house_rents,
    # hotel_rents, stakeholder, max_stakes, buy_in, ...) plus game state:
    # stakes, houses, hotels, mortgaged, pot.
    attributes: dict = field(default_factory=dict)

    # -- ownership -----------------------------------------------------------

    @property
    def stakes(self):
        """[{"player": name, "percent": n, ...}]. Empty when nobody owns it."""
        return self.attributes.get("stakes", [])

    @property
    def owner(self):
        """The sole owner (one stake of 100%), or None."""
        stakes = self.stakes
        if len(stakes) == 1 and stakes[0]["percent"] >= 100:
            return stakes[0]["player"]
        return None

    def set_owner(self, name):
        if name:
            self.attributes["stakes"] = [{"player": name, "percent": 100}]
        else:
            self.attributes.pop("stakes", None)

    def stake_of(self, name):
        """The (first) stake entry held by ``name``, or None."""
        for stake in self.stakes:
            if _same(stake["player"], name):
                return stake
        return None

    def stakes_held(self, name):
        """Every stake entry held by ``name`` (pooled squares can have several)."""
        return [stake for stake in self.stakes if _same(stake["player"], name)]

    @property
    def pooled(self):
        """A stakeholder square: collects a pot shared by its stakeholders."""
        return bool(self.attributes.get("stakeholder"))

    @property
    def pot(self):
        return self.attributes.get("pot", 0)

    # -- buildings -----------------------------------------------------------

    @property
    def houses(self):
        return self.attributes.get("houses", 0)

    @property
    def hotels(self):
        return self.attributes.get("hotels", 0)

    @property
    def mortgaged(self):
        return bool(self.attributes.get("mortgaged"))

    def int_list(self, key):
        """A list of whole numbers from the board file (a list or one number)."""
        raw = self.attributes.get(key)
        if raw is None:
            return []
        if isinstance(raw, list):
            return [int(v) for v in raw]
        return [int(raw)]

    def to_dict(self):
        attrs = copy.deepcopy(self.attributes)
        attrs["owner"] = self.owner  # convenience for the page
        return {"index": self.index, "name": self.name, "type": self.type, "attributes": attrs}


class Board:
    """One looping track of squares."""

    def __init__(self, board_id, squares, name=None, groups=None, attributes=None):
        if not squares:
            raise ValueError("A Recursopoly board needs at least one square")
        self.board_id = board_id
        self.name = name or f"Board {board_id}"
        self.squares = list(squares)
        # Colour groups: {"brown": {"name": "Brown", "colour": "#8b4a2b"}}.
        self.groups = dict(groups or {})
        # Other board-level keys from the board file (Phase 5: go_salary, ...).
        self.attributes = dict(attributes or {})

    def __len__(self):
        return len(self.squares)

    @property
    def size(self):
        return len(self.squares)

    def square(self, index):
        return self.squares[index % self.size]

    def find_first(self, square_type):
        """Index of the first square of ``square_type``, or None."""
        for sq in self.squares:
            if sq.type == square_type:
                return sq.index
        return None

    def find_by_name(self, name):
        """Index of the first square called ``name`` (any case), or None."""
        for sq in self.squares:
            if _same(sq.name, name):
                return sq.index
        return None

    def group(self, group):
        """All property squares in colour group ``group``."""
        return [sq for sq in self.squares
                if sq.type == "property" and sq.attributes.get("group") == group]

    def pools(self):
        return [sq for sq in self.squares if sq.pooled]

    @property
    def go_index(self):
        found = self.find_first("go")
        return 0 if found is None else found

    @property
    def jail_index(self):
        found = self.find_first("jail")
        # Fall back to the classic "first corner" if the board has no jail.
        return self.size // 4 if found is None else found

    def to_dict(self):
        return {
            "board_id": self.board_id,
            "name": self.name,
            "size": self.size,
            "groups": copy.deepcopy(self.groups),
            "attributes": dict(self.attributes),
            "squares": [sq.to_dict() for sq in self.squares],
        }


def _whole(value, where):
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{where} must be a whole number of 0 or more")
    return value


def parse_board_data(data, board_id):
    """Build a :class:`Board` from parsed board JSON.

    Format (see boards/classic_board.json)::

        {"name": "...", "groups": {"brown": {"name": "Brown", "colour": "#8b4a2b"}},
         "squares": [{"index": 0, "name": "GO", "type": "go"},
                     {"index": 1, "name": "Old Kent Road", "type": "property",
                      "group": "brown", "price": 60, "rent": 2, ...}, ...]}

    Squares may be listed in any order, and indexes may have gaps: missing
    positions become blank squares. The board runs from index 0 to the
    highest index given (or to "size" - 1 if the file sets a larger "size").
    The data is copied, so each game gets its own squares to mutate.
    """
    if not isinstance(data, dict) or not isinstance(data.get("squares"), list) or not data["squares"]:
        raise ValueError(f"board {board_id}: needs a non-empty 'squares' list")
    by_index = {}
    for pos, raw in enumerate(data["squares"]):
        where = f"board {board_id} square #{pos + 1}"
        if not isinstance(raw, dict):
            raise ValueError(f"{where}: each square must be an object")
        idx = raw.get("index", pos)
        if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0:
            raise ValueError(f"{where}: index must be a whole number of 0 or more")
        if idx in by_index:
            raise ValueError(f"{where}: index {idx} is used twice")
        where = f"board {board_id} square {idx}"
        name, sq_type = raw.get("name"), raw.get("type")
        if not isinstance(name, str) or not name.strip() or not isinstance(sq_type, str) or not sq_type:
            raise ValueError(f"{where}: needs a 'name' and a 'type'")
        attrs = copy.deepcopy({k: v for k, v in raw.items() if k not in ("index", "name", "type")})
        for key in ("price", "rent", "amount", "house_cost", "hotel_cost", "buy_in"):
            if key in attrs:
                _whole(attrs[key], f"{where} ({name}) {key}")
        for key in ("house_rents", "hotel_rents", "rents", "dice_multipliers"):
            if key in attrs:
                values = attrs[key] if isinstance(attrs[key], list) else [attrs[key]]
                for v in values:
                    _whole(v, f"{where} ({name}) {key}")
        if attrs.get("stakeholder"):
            if _whole(attrs.get("max_stakes"), f"{where} ({name}) max_stakes") < 1:
                raise ValueError(f"{where} ({name}): max_stakes must be at least 1")
            _whole(attrs.get("buy_in"), f"{where} ({name}) buy_in")
        # Game state never comes from the file.
        for key in ("stakes", "houses", "hotels", "mortgaged", "pot", "owner"):
            attrs.pop(key, None)
        by_index[idx] = Square(idx, name.strip(), sq_type.strip().lower(), attrs)
    size = max(max(by_index) + 1, _whole(data.get("size", 0), f"board {board_id} size"))
    squares = [by_index.get(i) or Square(i, "", "blank", {}) for i in range(size)]
    meta = {k: v for k, v in data.items() if k not in ("name", "groups", "squares", "size")}
    return Board(board_id, squares, name=data.get("name"), groups=data.get("groups"), attributes=meta)


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------


def _parse_value(text):
    """Turn attribute text into an int where possible, else keep the string."""
    text = text.strip()
    try:
        return int(text)
    except ValueError:
        return text


def parse_attributes(text):
    """Parse ``key=value; key=value`` into a dict."""
    attrs = {}
    for part in text.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            key, value = part.split("=", 1)
            attrs[key.strip()] = _parse_value(value)
        else:
            attrs[part] = True  # bare flag
    return attrs


@dataclass
class Card:
    deck: str
    text: str
    effect: str
    params: dict = field(default_factory=dict)


def parse_cards_text(text, deck):
    """Parse a deck file: one ``text | effect | key=value; ...`` card per line."""
    cards = []
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2 or not parts[0]:
            raise ValueError(f"{deck} card line {line_no}: expected 'text | effect'")
        effect = parts[1].lower()
        if effect not in CARD_EFFECTS:
            raise ValueError(f"{deck} card line {line_no}: unknown effect {effect!r}")
        params = parse_attributes(parts[2]) if len(parts) > 2 else {}
        cards.append(Card(deck, parts[0], effect, params))
    return cards


class Deck:
    """A shuffled pile. Drawn cards go to the bottom, except Get Out of Jail
    Free cards, which the player keeps until they are used."""

    def __init__(self, name, cards, rng):
        self.name = name
        self.cards = list(cards)
        rng.shuffle(self.cards)

    def draw(self):
        if not self.cards:
            return None
        card = self.cards.pop(0)
        if card.effect != "get_out_of_jail_free":
            self.cards.append(card)
        return card

    def put_back(self, card):
        self.cards.append(card)


# ---------------------------------------------------------------------------
# Players
# ---------------------------------------------------------------------------


@dataclass
class Player:
    name: str
    colour: str
    money: int
    position: Position
    join_order: int
    # Secret handed to the player's browser so it can reclaim this seat after
    # a page change or reconnect.
    token: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    connected: bool = True
    disconnected_since: float = None
    left: bool = False  # left voluntarily; never gets another turn
    bankrupt: bool = False
    doubles_in_a_row: int = 0
    laps: int = 0  # times the player has passed or landed on Go
    in_jail: bool = False
    jail_turns: int = 0  # failed attempts to roll doubles while in jail
    jail_cards: list = field(default_factory=list)  # held Get Out of Jail Free Cards
    # Unpaid amounts: [{"creditor": name or None, "amount", "reason", "category"}]
    debts: list = field(default_factory=list)
    # Extensible per-player state for later phases (journeys, ...).
    attributes: dict = field(default_factory=dict)

    @property
    def in_game(self):
        """Still playing (not bankrupt and hasn't left)."""
        return not self.left and not self.bankrupt

    @property
    def active(self):
        """Can this player take a turn right now?"""
        return self.connected and self.in_game

    @property
    def debt_total(self):
        return sum(d["amount"] for d in self.debts)

    def to_dict(self):
        # The token is deliberately NOT included: state is broadcast to all.
        return {
            "name": self.name,
            "colour": self.colour,
            "money": self.money,
            "position": self.position.to_dict(),
            "join_order": self.join_order,
            "connected": self.connected,
            "left": self.left,
            "bankrupt": self.bankrupt,
            "laps": self.laps,
            "in_jail": self.in_jail,
            "jail_turns": self.jail_turns,
            "jail_cards": len(self.jail_cards),
            "debt": self.debt_total,
            "attributes": dict(self.attributes),
        }


@dataclass
class GameEvent:
    """Something worth recording in scores.csv."""

    event_type: str
    player_name: str = ""
    board_id: int = None
    position: int = None
    money: int = None
    details: str = ""


# ---------------------------------------------------------------------------
# Join codes
# ---------------------------------------------------------------------------


def generate_join_code(length, existing=(), rng=None):
    """Return a join code of ``length`` characters not present in ``existing``."""
    rng = rng or secrets.SystemRandom()
    for _ in range(10000):
        code = "".join(rng.choice(JOIN_CODE_ALPHABET) for _ in range(length))
        if code not in existing:
            return code
    raise RuntimeError("Could not generate a unique Recursopoly join code")


def normalise_join_code(code):
    return (code or "").strip().upper()


def clean_name(name):
    """Validate and tidy a display name."""
    name = " ".join((name or "").split())
    if not name:
        raise GameError("bad_name", "Please enter a display name.")
    if len(name) > MAX_NAME_LENGTH:
        raise GameError("bad_name", f"Names can be at most {MAX_NAME_LENGTH} characters.")
    return name


# ---------------------------------------------------------------------------
# Game
# ---------------------------------------------------------------------------


class Game:
    """One Recursopoly game session, governed by one rule set."""

    def __init__(self, join_code, ruleset, rng=None):
        """
        ``ruleset``: a rulesets.RuleSet (anything with ``id``, ``name``,
        ``description``, ``values``, ``board`` and ``decks``).
        ``rng``: a random.Random, injectable so tests can fix dice and decks.
        """
        self.join_code = join_code
        self.ruleset = ruleset
        self.rules = dict(ruleset.values)
        self.rng = rng or random.SystemRandom()
        # Boards are nested: board 0 is the outer board, higher ids are
        # smaller boards further in.
        self.boards = {bid: parse_board_data(data, bid) for bid, data in enumerate(ruleset.boards)}
        self.decks = {name: Deck(name, cards, self.rng) for name, cards in ruleset.decks.items()}

        self.status = GameStatus.LOBBY
        self.players = []  # join order
        self.host_name = None
        self.current_index = None  # index into self.players
        self.turn_state = None
        self.turn_number = 0
        self.last_roll = None
        self.last_card = None  # {"player", "deck", "label", "text"} of the latest card
        # What the active player must choose before the turn can continue
        # (only set while turn_state is AWAITING_DECISION): a "buy",
        # "buy_stake" or "debt" decision.
        self.pending_decision = None
        self.trades = []  # open trade offers
        self._next_trade_id = 1
        self.eliminated = []  # names, in the order players went bankrupt or left
        self.winner = None
        self.created_at = time.time()
        # When the active player last did something (for the turn timer).
        self.turn_activity_at = None
        # Seconds an idle turn may last (0 = no timer); the web layer sets it
        # from config.txt and the host may change it in the lobby.
        self.turn_timer = 0
        # Rule values the host changed in the lobby (key -> value).
        self.rule_changes = {}

        self.log = []  # human-readable lines for the event log panel
        self._events = []  # GameEvent queue for scores.csv

    # -- helpers -----------------------------------------------------------

    def _rule(self, key):
        """A value from this game's rule set (always present: rule sets fall
        back to classic for anything they leave out)."""
        return self.rules[key]

    @property
    def start_board_id(self):
        return min(self.boards)

    def board_for(self, player):
        return self.boards[player.position.board_id]

    def square_at(self, position):
        return self.boards[position.board_id].square(position.index)

    def go_salary_for(self, board):
        # Phase 5: nested boards can override the Go salary in their file.
        return board.attributes.get("go_salary", self._rule("go_salary"))

    def get_player(self, name):
        for p in self.players:
            if _same(p.name, name):
                return p
        return None

    def _require_player(self, name):
        player = self.get_player(name or "")
        if player is None:
            raise GameError("unknown_player", "You are not a player in this game.")
        return player

    def players_in_game(self):
        return [p for p in self.players if p.in_game]

    @property
    def current_player(self):
        if self.current_index is None or not self.players:
            return None
        return self.players[self.current_index]

    def _require_in_progress(self):
        if self.status != GameStatus.IN_PROGRESS:
            raise GameError("not_started", "The game is not in progress.")

    def _require_current(self, name):
        self._require_in_progress()
        player = self._require_player(name)
        if player is not self.current_player:
            raise GameError("not_your_turn", "It's not your turn.")
        return player

    def _say(self, message):
        self.log.append({"time": time.time(), "message": message})
        del self.log[:-MAX_LOG_LINES]

    def _event(self, event_type, player=None, details=""):
        self._events.append(
            GameEvent(
                event_type=event_type,
                player_name=player.name if player else "",
                board_id=player.position.board_id if player else None,
                position=player.position.index if player else None,
                money=player.money if player else None,
                details=details,
            )
        )

    def drain_events(self):
        """Return and clear queued GameEvents (for the score logger)."""
        events, self._events = self._events, []
        return events

    # -- lobby -------------------------------------------------------------

    def check_can_join(self, name, token=None):
        """Raise GameError if ``name`` can't join or reclaim a seat now.
        Returns ``(tidied name, the seat to reclaim or None)``."""
        name = clean_name(name)
        existing = self.get_player(name)
        if existing is not None:
            if existing.left:
                raise GameError("left", f"{existing.name} has left this game.")
            if self.holds_seat(existing, token) or not existing.connected:
                return name, existing
            raise GameError("duplicate_name", f"The name '{name}' is already taken in this game.")
        if self.status == GameStatus.IN_PROGRESS:
            raise GameError("started", "That game has already started.")
        if self.status == GameStatus.ENDED:
            raise GameError("ended", "That game has ended.")
        if len(self.players) >= self._rule("max_players"):
            raise GameError("full", "That game is full.")
        return name, None

    @staticmethod
    def holds_seat(player, token):
        """Is ``token`` the secret given out with this player's seat?"""
        return bool(player and isinstance(token, str) and token
                    and secrets.compare_digest(token.encode(), player.token.encode()))

    def add_player(self, name, token=None):
        """Join the game, or reclaim a seat.

        Returns ``(player, rejoined)``. A player can reclaim an existing seat
        if they supply its token, or if that seat is currently disconnected
        (same name + code rejoin).
        """
        name, existing = self.check_can_join(name, token)
        if existing is not None:
            self._reconnect(existing)
            return existing, True

        order = len(self.players)
        player = Player(
            name=name,
            colour=PLAYER_COLOURS[order % len(PLAYER_COLOURS)],
            money=self._rule("starting_money"),
            position=Position(self.start_board_id, self.boards[self.start_board_id].go_index),
            join_order=order,
        )
        self.players.append(player)
        if self.host_name is None:
            self.host_name = player.name
        self._say(f"{player.name} joined the game.")
        return player, False

    def _reconnect(self, player):
        was_connected = player.connected
        player.connected = True
        player.disconnected_since = None
        # Only announce the return if the absence was announced; quick page
        # changes (lobby -> game) should not clutter the event log.
        if not was_connected and player.attributes.pop("announced_offline", False):
            self._say(f"{player.name} reconnected.")

    def mark_disconnected(self, name, now=None):
        """Flag a player as disconnected. Their turn is skipped later by
        :meth:`skip_turn_if_disconnected` once the grace period is over."""
        player = self.get_player(name)
        if player is None or not player.connected:
            return
        player.connected = False
        player.disconnected_since = time.time() if now is None else now

    def check_disconnect(self, name, now=None, grace=0):
        """Called once a disconnected player's grace period is over.

        If they are still gone, announce it in the log and skip their turn if
        it is theirs. Returns True if anything changed.
        """
        player = self.get_player(name)
        if player is None or player.connected or player.disconnected_since is None:
            return False
        now = time.time() if now is None else now
        if now - player.disconnected_since < grace:
            return False
        changed = False
        if player.in_game and not player.attributes.get("announced_offline"):
            player.attributes["announced_offline"] = True
            self._say(f"{player.name} disconnected.")
            changed = True
        return self.skip_turn_if_disconnected(now=now, grace=grace) or changed

    def remove_player(self, name):
        """A player leaves voluntarily.

        In the lobby their seat is freed (and host passes on if needed). Once
        the game has started they are out: their properties and stakes go
        back to the bank and they never play again.
        """
        player = self._require_player(name)
        if self.status == GameStatus.LOBBY:
            self.players.remove(player)
            for i, p in enumerate(self.players):
                p.join_order = i
                p.colour = PLAYER_COLOURS[i % len(PLAYER_COLOURS)]
            if self.host_name == player.name:
                self.host_name = self.players[0].name if self.players else None
                if self.host_name:
                    self._say(f"{self.host_name} is now the host.")
            self._say(f"{player.name} left the game.")
            return

        was_current = player is self.current_player
        was_in_game = player.in_game
        player.left = True
        player.connected = False
        self._say(f"{player.name} left the game.")
        if self.status != GameStatus.IN_PROGRESS or not was_in_game:
            return
        self._release_assets_to_bank(player)
        player.debts = []
        self.eliminated.append(player.name)
        self._cancel_trades_with(player)
        if self._check_for_winner():
            return
        if was_current:
            self._advance_turn()
        else:
            self._leave_auction(player)

    def set_rules(self, requested_by, values, turn_timer=None):
        """The host changes this game's rule values before it starts.

        ``values`` is a complete, already validated set of flat rule values
        (see rulesets.validate_values). Players already seated get the new
        starting money. The rule set files are not touched.
        """
        if not self.is_host(requested_by):
            raise GameError("not_host", "Only the host can change the rules.")
        if self.status != GameStatus.LOBBY:
            raise GameError("started", "The rules can only be changed before the game starts.")
        if len(self.players) > values["max_players"]:
            raise GameError("bad_rules", f"{len(self.players)} players have already joined; "
                                         f"the maximum can't be lower than that.")
        changed = {k: v for k, v in values.items() if self.rules.get(k) != v}
        self.rules = dict(values)
        self.rule_changes = {k: v for k, v in values.items() if self.ruleset.values.get(k) != v}
        for player in self.players:
            player.money = self._rule("starting_money")
        if turn_timer is not None and turn_timer != self.turn_timer:
            self.turn_timer = turn_timer
            changed["turn_timer"] = turn_timer
        if changed:
            self._say(f"{requested_by} changed the rules: " +
                      ", ".join(k.replace("_", " ") for k in changed) + ".")
        return changed

    def is_host(self, name):
        return self.host_name is not None and _same(name, self.host_name)

    def start(self, requested_by):
        if not self.is_host(requested_by):
            raise GameError("not_host", "Only the host can start the game.")
        if self.status != GameStatus.LOBBY:
            raise GameError("started", "The game has already started.")
        playing = [p for p in self.players if not p.left]
        if len(playing) < self._rule("min_players"):
            raise GameError(
                "not_enough_players",
                f"At least {self._rule('min_players')} players are needed to start.",
            )
        if not any(p.active for p in playing):
            raise GameError("not_enough_players", "No connected players to start with.")

        self.status = GameStatus.IN_PROGRESS
        self.turn_number = 1
        self.current_index = None
        self._say(f"The game of Recursopoly has started, playing {self.ruleset.name} rules!")
        for p in self.players:
            self._event("game_started", p, details=(
                f"players={len(self.players)}; ruleset={self.ruleset.id}"
                + ("; custom_rules=yes" if self.rule_changes else "")))
        self._begin_turn(self._next_active_index(-1))

    # -- turns -------------------------------------------------------------

    def _next_active_index(self, from_index):
        """Index of the next connected, in-game player after ``from_index``
        (wrapping), or None if nobody can play."""
        n = len(self.players)
        for step in range(1, n + 1):
            idx = (from_index + step) % n
            if self.players[idx].active:
                return idx
        return None

    def _begin_turn(self, index):
        if index is None:
            # Nobody is connected. Keep the turn where it is; it will be
            # handed on when someone reconnects.
            self.turn_state = TurnState.WAITING_TO_ROLL
            return
        self.current_index = index
        self.pending_decision = None
        self.turn_activity_at = time.time()
        player = self.players[index]
        player.doubles_in_a_row = 0
        self.turn_state = TurnState.WAITING_TO_ROLL
        self._say(f"It's {player.name}'s turn." + (" They are in jail." if player.in_jail else ""))
        if player.debts:
            # Debts run up on someone else's turn are settled before rolling.
            self._open_debt_decision(player, turn_start=True)

    def _advance_turn(self):
        if self.status != GameStatus.IN_PROGRESS:
            return
        self.turn_state = TurnState.TURN_OVER
        self.pending_decision = None
        start = -1 if self.current_index is None else self.current_index
        nxt = self._next_active_index(start)
        if nxt is not None and nxt <= start:
            self.turn_number += 1
        self._begin_turn(nxt)

    def skip_turn_if_disconnected(self, now=None, grace=0):
        """Skip the current turn if its player has been gone for ``grace`` s.

        Also hands the turn on if the current player is inactive and nobody
        held the turn (e.g. everyone had disconnected). Returns True if the
        turn moved.
        """
        if self.status != GameStatus.IN_PROGRESS:
            return False
        player = self.current_player
        if player is None:
            idx = self._next_active_index(-1)
            if idx is not None:
                self._begin_turn(idx)
                return True
            return False
        if player.active:
            return False
        if self.pending_decision and self.pending_decision["type"] == "auction":
            return False  # let the auction finish; the turn is skipped after it
        if player.in_game and player.disconnected_since is not None:
            now = time.time() if now is None else now
            if now - player.disconnected_since < grace:
                return False
        before = self.current_index
        if player.in_game:
            self._say(f"{player.name} is not connected; skipping their turn.")
        decision = self.pending_decision
        if decision and decision["type"] in ("buy", "buy_stake"):
            self._say(f"{player.name} did not buy {decision['square']}.")
        elif decision and decision["type"] == "travel":
            self._say(f"{player.name} stayed on {decision['from']}.")
        # An unpaid debt stays with the player and is settled on their next turn.
        self._advance_turn()
        return self.current_index != before

    def touch(self, now=None):
        """Note that the active player just did something (resets the turn
        timer)."""
        self.turn_activity_at = time.time() if now is None else now

    def end_idle_turn(self, limit, now=None):
        """End the current turn if its player has done nothing for ``limit``
        seconds (the optional turn timer). A pending purchase is declined, a
        pending train ride is skipped, and an unpaid debt carries over to the
        player's next turn. Returns True if the turn was ended."""
        if self.status != GameStatus.IN_PROGRESS or not limit or self.current_player is None:
            return False
        now = time.time() if now is None else now
        if self.turn_activity_at is None:
            self.turn_activity_at = now
            return False
        if now - self.turn_activity_at < limit:
            return False
        player = self.current_player
        decision = self.pending_decision
        if decision and decision["type"] == "auction":
            return False  # the auction has its own timer (end_idle_auction)
        self._say(f"{player.name} ran out of time; their turn is over.")
        if decision and decision["type"] in ("buy", "buy_stake"):
            self._say(f"{player.name} did not buy {decision['square']}.")
        elif decision and decision["type"] == "travel":
            self._say(f"{player.name} stayed on {decision['from']}.")
        self._event("turn_timed_out", player, details=f"limit={limit}")
        self._advance_turn()
        return True

    def roll_dice(self):
        return self.rng.randint(1, 6), self.rng.randint(1, 6)

    def roll(self, name, dice=None):
        """The named player rolls the dice and moves.

        ``dice`` may be supplied by tests; the web layer never passes it, so
        all rolling happens here on the server.
        Returns a dict describing what happened.
        """
        player = self._require_current(name)
        if self.turn_state != TurnState.WAITING_TO_ROLL:
            raise GameError("bad_state", "You can't roll right now.")

        d1, d2 = dice if dice is not None else self.roll_dice()
        total = d1 + d2
        doubles = d1 == d2
        # "id" counts rolls so the page can tell a new roll from a repeat.
        self.last_roll = {"id": (self.last_roll or {}).get("id", 0) + 1, "player": player.name,
                          "dice": [d1, d2], "total": total, "doubles": doubles}
        result = {"dice": [d1, d2], "total": total, "doubles": doubles,
                  "passed_go": 0, "jailed": False, "roll_again": False}
        roll_details = f"dice={d1}+{d2}; total={total}; doubles={'yes' if doubles else 'no'}"

        if player.in_jail:
            return self._roll_in_jail(player, d1, d2, result, roll_details)

        if doubles:
            player.doubles_in_a_row += 1
        else:
            player.doubles_in_a_row = 0

        limit = self._rule("doubles_before_jail")
        if doubles and player.doubles_in_a_row >= limit:
            self._say(f"{player.name} rolled {d1} + {d2}: {limit} doubles in a row!")
            self._event("roll", player, details=roll_details)
            self._send_to_jail(player, f"{limit} doubles in a row")
            result["jailed"] = True
            self._advance_turn()
            return result

        self._move_and_land(player, total, result, roll_details, f"rolled {d1} + {d2}")
        return self._after_move(player, doubles, result)

    def _move_and_land(self, player, steps, result, roll_details, verb):
        result["passed_go"] = self._move_forward(player, steps)
        square = self.square_at(player.position)
        self._say(f"{player.name} {verb} and moved to {square.name}.")
        self._event("roll", player, details=f"{roll_details}; square={square.name}")
        result["square"] = square.to_dict()
        self._resolve_landing(player, square)

    def _after_move(self, player, doubles, result):
        """Decide what happens once a move and its landing effects are done."""
        if self.status != GameStatus.IN_PROGRESS:
            return result
        if player.in_jail:
            # Sent to jail by the square or a card: the turn ends, even on doubles.
            result["jailed"] = True
            self._advance_turn()
            return result
        if player.debts:
            self._open_debt_decision(player, roll_again=doubles)
        elif self.turn_state == TurnState.AWAITING_DECISION:
            # A buy offer: the turn pauses until the player calls decide().
            self.pending_decision["roll_again"] = doubles
        elif not self._offer_travel(player, doubles):
            result["roll_again"] = self._finish_move(player, doubles)
            return result
        result["decision"] = dict(self.pending_decision)
        return result

    def _continue_turn(self, player, doubles):
        """After a buy or debt decision on a square: offer train travel if the
        player is on a station, otherwise finish the move."""
        if not self._offer_travel(player, doubles):
            self._finish_move(player, doubles)

    def _finish_move(self, player, doubles):
        """End of a move: roll again on doubles, otherwise pass the turn.
        Returns True if the player rolls again."""
        if doubles:
            self._say(f"{player.name} rolled doubles and rolls again.")
            self.turn_state = TurnState.WAITING_TO_ROLL
            return True
        self._advance_turn()
        return False

    def decide(self, name, choice):
        """The active player answers the pending decision.

        * "buy" and "buy_stake" decisions: choice "buy" or "decline".
        * "debt" decisions: choice "pay" (once enough money is raised) or
          "bankrupt".
        * "travel" decisions: choice "stay" or "travel:<board_id>:<index>".
        """
        player = self._require_current(name)
        decision = self.pending_decision
        if self.turn_state != TurnState.AWAITING_DECISION or decision is None:
            raise GameError("bad_state", "There is nothing to decide right now.")

        if decision["type"] in ("buy", "buy_stake"):
            if choice not in ("buy", "decline"):
                raise GameError("bad_choice", "Choose to buy or decline.")
            square = self.square_at(Position(decision["board_id"], decision["index"]))
            if choice == "buy" and decision["type"] == "buy":
                self._buy(player, square)
            elif choice == "buy":
                self._buy_stake(player, square)
            else:
                self._say(f"{player.name} decided not to buy {square.name}.")
            self.pending_decision = None
            if (choice == "decline" and decision["type"] == "buy"
                    and self._start_auction(square, decision.get("roll_again", False))):
                return
            self._continue_turn(player, decision.get("roll_again", False))
            return

        if decision["type"] == "auction":
            raise GameError("bad_state", "An auction is running: bid or pass.")

        if decision["type"] == "debt":
            if choice == "pay":
                self._settle_debts(player)
                self.pending_decision = None
                if decision.get("turn_start"):
                    self.turn_state = TurnState.WAITING_TO_ROLL
                else:
                    self._continue_turn(player, decision.get("roll_again", False))
            elif choice == "bankrupt":
                self._declare_bankrupt(player)
            else:
                raise GameError("bad_choice", "Choose to pay or declare bankruptcy.")
            return

        if decision["type"] == "travel":
            if choice == "stay":
                self._say(f"{player.name} stayed on {decision['from']}.")
            else:
                self._travel(player, choice, decision["options"])
            self.pending_decision = None
            self._finish_move(player, decision.get("roll_again", False))
            return

        raise GameError("bad_choice", "Unknown decision.")  # pragma: no cover

    # -- moving ------------------------------------------------------------

    def _move_forward(self, player, steps):
        """Move ``steps`` squares along the player's current board, paying the
        Go salary for each pass of (or landing on) Go. Returns passes of Go."""
        board = self.board_for(player)
        start = player.position.index
        go = board.go_index
        # Number of squares k in (start, start+steps] that are Go.
        passes = sum(1 for k in range(start + 1, start + steps + 1) if k % board.size == go)
        player.position = Position(board.board_id, (start + steps) % board.size)
        salary = self.go_salary_for(board)
        for _ in range(passes):
            player.laps += 1
            player.money += salary
            self._say(f"{player.name} passed Go and collected {money(salary)}.")
            self._event("passed_go", player, details=f"salary={salary}")
        return passes

    def _move_to_index(self, player, index):
        """Advance (forwards, collecting Go) to square ``index``."""
        board = self.board_for(player)
        steps = (index - player.position.index) % board.size
        self._move_forward(player, steps)

    # -- train travel (nested boards) ----------------------------------------

    def ticket_price(self, board_id):
        """Fare to reach a station on ``board_id`` (dearer further inward)."""
        prices = self._rule("ticket_prices")
        return prices[min(board_id, len(prices) - 1)] if prices else None

    def travel_options(self, player):
        """Stations on other boards the player can buy a ticket to, when they
        stand on a station. [] on single-board rule sets."""
        here = self.square_at(player.position)
        if len(self.boards) < 2 or here.type != "station":
            return []
        options = []
        for bid, board in sorted(self.boards.items()):
            if bid == player.position.board_id:
                continue
            price = self.ticket_price(bid)
            if price is None:
                continue
            for sq in board.squares:
                if sq.type == "station":
                    options.append({"board_id": bid, "index": sq.index, "name": sq.name,
                                    "board": board.name, "price": price})
        return options

    def _offer_travel(self, player, doubles):
        """Offer a train ticket if the player is on a station. Returns True if
        the turn now waits for their choice. With choose_destination off the
        ticket is bought automatically instead (see _auto_travel)."""
        if player.debts or player.in_jail:
            return False
        if not self._rule("choose_destination"):
            self._auto_travel(player)
            return False
        options = [o for o in self.travel_options(player) if o["price"] <= player.money]
        if not options:
            return False
        here = self.square_at(player.position)
        self.pending_decision = {
            "type": "travel",
            "player": player.name,
            "from": here.name,
            "options": options,
            "roll_again": doubles,
        }
        self.turn_state = TurnState.AWAITING_DECISION
        return True

    def next_board_id(self, board_id):
        """Automatic tickets go one board inward; from the innermost board
        they go back to the outer board."""
        ids = sorted(self.boards)
        pos = ids.index(board_id)
        return ids[pos + 1] if pos + 1 < len(ids) else ids[0]

    def _matching_station(self, from_square, from_board, to_board):
        """The station on ``to_board`` in the position closest to where
        ``from_square`` sits on its own board (measured round the loop)."""
        where = from_square.index / from_board.size
        stations = [sq for sq in to_board.squares if sq.type == "station"]

        def distance(sq):
            d = abs(sq.index / to_board.size - where)
            return min(d, 1 - d)
        return min(stations, key=lambda sq: (distance(sq), sq.index)) if stations else None

    def _auto_travel(self, player):
        """Automatic tickets: landing on a station always takes the player one
        board inward (or from the innermost board back to the outer board),
        paying that board's fare. A player who can't afford it stays put."""
        here = self.square_at(player.position)
        if len(self.boards) < 2 or here.type != "station":
            return
        from_board = self.board_for(player)
        dest_board = self.boards[self.next_board_id(from_board.board_id)]
        dest = self._matching_station(here, from_board, dest_board)
        price = self.ticket_price(dest_board.board_id)
        if dest is None or price is None:
            return
        if player.money < price:
            self._say(f"{player.name} can't afford the {money(price)} ticket to {dest_board.name}, "
                      f"so stays on {here.name}.")
            return
        self._ride_train(player, {"board_id": dest_board.board_id, "index": dest.index,
                                  "name": dest.name, "board": dest_board.name, "price": price},
                         automatic=True)

    def _travel(self, player, choice, options):
        """Buy a ticket and move to the chosen station. Arriving has no landing
        effects; the player's next roll continues on the new board."""
        try:
            _, board_id, index = str(choice).split(":")
            board_id, index = int(board_id), int(index)
        except ValueError:
            raise GameError("bad_choice", "Choose a destination or stay.") from None
        option = next((o for o in options if o["board_id"] == board_id and o["index"] == index), None)
        if option is None:
            raise GameError("bad_choice", "You can't travel there from here.")
        if player.money < option["price"]:
            raise GameError("cant_afford", f"You need {money(option['price'])} for that ticket.")
        self._ride_train(player, option)

    def _ride_train(self, player, option, automatic=False):
        """Pay the fare and move to the destination station."""
        origin = self.square_at(player.position)
        from_board = self.board_for(player)
        player.money -= option["price"]
        player.position = Position(option["board_id"], option["index"])
        player.attributes["journeys"] = player.attributes.get("journeys", 0) + 1
        how = "took the train" if automatic else "bought a ticket"
        self._say(f"{player.name} {how} ({money(option['price'])}) from {origin.name} to "
                  f"{option['name']} on {option['board']}.")
        self._event("ticket_purchased", player,
                    details=f"from={origin.name}; to={option['name']}; price={option['price']}; "
                            f"automatic={'yes' if automatic else 'no'}")
        self._event("board_changed", player,
                    details=f"from_board={from_board.board_id}; to_board={option['board_id']}")

    # -- jail --------------------------------------------------------------

    def _send_to_jail(self, player, reason):
        board = self.board_for(player)
        if board.find_first("jail") is None:
            # Boards without a jail send players to the outer board's jail.
            board = self.boards[self.start_board_id]
        player.position = Position(board.board_id, board.jail_index)
        player.doubles_in_a_row = 0
        player.in_jail = True
        player.jail_turns = 0
        self._say(f"{player.name} goes to jail ({reason}).")
        self._event("jailed", player, details=reason)

    def _release_from_jail(self, player, how):
        player.in_jail = False
        player.jail_turns = 0
        self._say(f"{player.name} is out of jail ({how}).")
        self._event("released_from_jail", player, details=how)

    def _roll_in_jail(self, player, d1, d2, result, roll_details):
        """A jailed player's roll: doubles free them; otherwise they wait, and
        on the last allowed attempt they must pay the fine and move."""
        total = d1 + d2
        if d1 == d2:
            self._release_from_jail(player, "rolled doubles")
            # Leaving jail on doubles does not earn another roll.
            self._move_and_land(player, total, result, roll_details, f"rolled {d1} + {d2}")
            return self._after_move(player, False, result)

        player.jail_turns += 1
        max_turns = self._rule("max_jail_turns")
        if player.jail_turns < max_turns:
            self._say(f"{player.name} rolled {d1} + {d2} and stays in jail "
                      f"(attempt {player.jail_turns} of {max_turns}).")
            self._event("roll", player, details=f"{roll_details}; in_jail=yes")
            self._advance_turn()
            return result

        fine = self._rule("jail_fine")
        self._say(f"{player.name} rolled {d1} + {d2} on their last try and must pay the "
                  f"{money(fine)} fine.")
        self._pay(player, fine, None, "jail fine", category="fines")
        self._event("jail_fine_paid", player, details=f"amount={fine}; forced=yes")
        self._release_from_jail(player, "paid the fine")
        self._move_and_land(player, total, result, roll_details, "left jail")
        return self._after_move(player, False, result)

    def pay_jail_fine(self, name):
        """Pay the fine before rolling to leave jail; the player then rolls
        normally."""
        player = self._require_current(name)
        if not player.in_jail:
            raise GameError("not_in_jail", "You are not in jail.")
        if self.turn_state != TurnState.WAITING_TO_ROLL:
            raise GameError("bad_state", "You can only pay the fine before rolling.")
        fine = self._rule("jail_fine")
        if player.money < fine:
            raise GameError("cant_afford", f"You need {money(fine)} to pay the fine.")
        self._pay(player, fine, None, "jail fine", category="fines")
        self._event("jail_fine_paid", player, details=f"amount={fine}; forced=no")
        self._release_from_jail(player, f"paid the {money(fine)} fine")

    def use_jail_card(self, name):
        player = self._require_current(name)
        if not player.in_jail:
            raise GameError("not_in_jail", "You are not in jail.")
        if self.turn_state != TurnState.WAITING_TO_ROLL:
            raise GameError("bad_state", "You can only use a card before rolling.")
        if not player.jail_cards:
            raise GameError("no_card", "You don't have a Get Out of Jail Free card.")
        card = player.jail_cards.pop(0)
        self._return_card(card)
        self._event("jail_card_used", player, details=f"deck={card.deck}")
        self._release_from_jail(player, "used a Get Out of Jail Free card")

    def _return_card(self, card):
        deck = self.decks.get(card.deck)
        if deck is not None:
            deck.put_back(card)

    # -- landing -----------------------------------------------------------

    def _resolve_landing(self, player, square, depth=0, rent_multiplier=1):
        """Apply the effect of landing on ``square``.

        Pooled squares pay out and offer stakes; ownable squares offer a
        purchase (pausing the turn) or charge rent; tax is charged through
        _pay; card squares draw from their deck. Go's salary is handled while
        moving. Phase 5 adds station travel offers.
        """
        if square.pooled:
            self._land_on_pool(player, square)
        elif square.type in OWNABLE_TYPES:
            if not square.stakes:
                self._offer_purchase(player, square)
            elif square.owner and not _same(square.owner, player.name):
                self._charge_rent(player, square, rent_multiplier)
        elif square.type == "tax":
            amount = square.attributes.get("amount", 0)
            if amount and self._pay(player, amount, None, square.name, category="taxes"):
                self._say(f"{player.name} paid {money(amount)} {square.name}.")
                self._event("tax_paid", player, details=f"square={square.name}; amount={amount}")
        elif square.type == "go_to_jail":
            self._send_to_jail(player, f"landed on {square.name}")
        elif square.type in self.decks:
            self._draw_card(player, square, depth)

    def _may_buy(self, player, square, price):
        """Common checks before offering anything for sale. Returns True if
        the offer can be made."""
        if player.debts:
            return False  # no shopping while in debt
        if self._rule("must_lap_before_buying") and player.laps < 1:
            self._say(f"{player.name} must complete a lap of the board before buying.")
            return False
        if player.money < price:
            self._say(f"{player.name} can't afford {square.name} ({money(price)}).")
            return False
        return True

    def _offer_purchase(self, player, square):
        price = square.attributes.get("price")
        if price is None:
            return  # no price in the board file means not for sale
        if not self._may_buy(player, square, price):
            if not player.debts:
                self._start_auction(square)  # the others may still want it
            return
        self.pending_decision = {
            "type": "buy",
            "player": player.name,
            "board_id": player.position.board_id,
            "index": player.position.index,
            "square": square.name,
            "price": price,
        }
        self.turn_state = TurnState.AWAITING_DECISION
        self._say(f"{player.name} can buy {square.name} for {money(price)}.")

    # -- auctions ----------------------------------------------------------

    def _may_bid(self, player):
        return (player.in_game and not player.debts
                and not (self._rule("must_lap_before_buying") and player.laps < 1)
                and player.money >= self._rule("auction_min_bid"))

    def _start_auction(self, square, roll_again=False, now=None):
        """Put an unowned square up for auction to every player who may bid
        (the lander included). Returns True if an auction started."""
        if not self._rule("auction_enabled"):
            return False
        bidders = [p.name for p in self.players_in_game() if self._may_bid(p)]
        if not bidders:
            self._say(f"Nobody can bid for {square.name}, so it stays with the bank.")
            return False
        now = time.time() if now is None else now
        position = self._square_position(square)
        self.pending_decision = {
            "type": "auction",
            "player": self.current_player.name,
            "board_id": position.board_id,
            "index": position.index,
            "square": square.name,
            "price": square.attributes.get("price"),
            "min_bid": self._rule("auction_min_bid"),
            "bids": [],  # [{"player", "amount"}], highest last
            "high_bid": 0,
            "high_bidder": None,
            "bidders": bidders,
            "passed": [],
            "seconds": self._rule("auction_seconds"),
            "ends_at": now + self._rule("auction_seconds"),
            "roll_again": roll_again,
        }
        self.turn_state = TurnState.AWAITING_DECISION
        self._say(f"{square.name} is up for auction! Bids start at "
                  f"{money(self._rule('auction_min_bid'))}.")
        self._event("auction_started", self.current_player, details=f"square={square.name}")
        return True

    def _square_position(self, square):
        for board_id, board in self.boards.items():
            if board.square(square.index) is square:
                return Position(board_id, square.index)
        raise ValueError(f"{square.name} is not on any board")  # pragma: no cover

    @property
    def auction(self):
        """The running auction (a pending decision), or None."""
        decision = self.pending_decision
        return decision if decision and decision["type"] == "auction" else None

    def _auction_bidder(self, name):
        auction = self.auction
        if auction is None or self.status != GameStatus.IN_PROGRESS:
            raise GameError("no_auction", "There is no auction running.")
        player = self._require_player(name)
        if player.name not in auction["bidders"] or player.name in auction["passed"]:
            raise GameError("not_bidding", "You are not bidding in this auction.")
        return auction, player

    def bid(self, name, amount, now=None):
        """Bid ``amount`` in the running auction. A bid must beat the highest
        bid (and be at least the opening bid) and the bidder must have the
        money."""
        auction, player = self._auction_bidder(name)
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            raise GameError("bad_bid", "A bid must be a whole number.") from None
        lowest = max(auction["min_bid"], auction["high_bid"] + 1)
        if amount < lowest:
            raise GameError("bad_bid", f"Bid at least {money(lowest)}.")
        if amount > player.money:
            raise GameError("cant_afford", f"You only have {money(player.money)}.")
        now = time.time() if now is None else now
        auction["bids"].append({"player": player.name, "amount": amount})
        auction["high_bid"], auction["high_bidder"] = amount, player.name
        auction["ends_at"] = now + auction["seconds"]
        self._say(f"{player.name} bids {money(amount)} for {auction['square']}.")
        self._check_auction_over()

    def pass_auction(self, name):
        """Drop out of the running auction. The highest bidder can't."""
        auction, player = self._auction_bidder(name)
        if player.name == auction["high_bidder"]:
            raise GameError("bad_state", "You have the highest bid, so you can't drop out.")
        auction["passed"].append(player.name)
        self._say(f"{player.name} drops out of the auction.")
        self._check_auction_over()

    def _leave_auction(self, player):
        """A player left the game: their bids no longer count."""
        auction = self.auction
        if auction is None or player.name not in auction["bidders"]:
            return
        auction["bidders"].remove(player.name)
        if player.name in auction["passed"]:
            auction["passed"].remove(player.name)
        auction["bids"] = [b for b in auction["bids"] if b["player"] != player.name]
        top = auction["bids"][-1] if auction["bids"] else None
        auction["high_bid"] = top["amount"] if top else 0
        auction["high_bidder"] = top["player"] if top else None
        self._check_auction_over()

    def _check_auction_over(self):
        auction = self.auction
        still_in = [n for n in auction["bidders"] if n not in auction["passed"]]
        if auction["high_bidder"] is not None and still_in == [auction["high_bidder"]]:
            self._close_auction()
        elif not still_in:
            self._close_auction()

    def end_idle_auction(self, now=None):
        """Close the running auction once nobody has bid for
        ``auction_seconds``. Returns True if it closed."""
        auction = self.auction
        if auction is None or self.status != GameStatus.IN_PROGRESS:
            return False
        now = time.time() if now is None else now
        if now < auction["ends_at"]:
            return False
        self._close_auction()
        return True

    def _close_auction(self):
        auction = self.pending_decision
        square = self.square_at(Position(auction["board_id"], auction["index"]))
        winner = self.get_player(auction["high_bidder"]) if auction["high_bidder"] else None
        amount = auction["high_bid"]
        if winner is not None and winner.in_game and winner.money >= amount and not square.stakes:
            winner.money -= amount
            square.set_owner(winner.name)
            self._say(f"{winner.name} won the auction and bought {square.name} for {money(amount)}.")
            self._event("purchase", winner, details=f"square={square.name}; price={amount}; auction=yes")
        elif winner is not None:
            self._say(f"{winner.name} can no longer pay {money(amount)}, so {square.name} stays "
                      f"with the bank.")
        else:
            self._say(f"Nobody bid for {square.name}, so it stays with the bank.")
        self.pending_decision = None
        self.turn_activity_at = time.time()
        player = self.current_player
        if player is not None and player.in_game:
            self._continue_turn(player, auction.get("roll_again", False))

    def _buy(self, player, square):
        price = square.attributes["price"]
        if player.money < price:
            raise GameError("cant_afford", f"You can't afford {square.name}.")
        player.money -= price
        square.set_owner(player.name)
        self._say(f"{player.name} bought {square.name} for {money(price)}.")
        self._event("purchase", player, details=f"square={square.name}; price={price}")

    def _charge_rent(self, player, square, multiplier=1):
        owner = self.get_player(square.owner)
        if owner is None or not owner.in_game:
            return
        if square.mortgaged:
            self._say(f"{square.name} is mortgaged, so no rent is due.")
            return
        dice_total = self.last_roll["total"] if self.last_roll else 0
        rent = self.rent_for(player.position.board_id, square, dice_total) * multiplier
        if rent <= 0:
            return
        if self._pay(player, rent, owner, f"rent for {square.name}"):
            self._say(f"{player.name} paid {money(rent)} rent to {owner.name} for {square.name}.")
            self._event("rent_paid", player,
                        details=f"square={square.name}; owner={owner.name}; amount={rent}")

    # -- pooled (stakeholder) squares --------------------------------------

    def _pool_for(self, player):
        """The pooled square that collects money paid on the player's board."""
        pools = self.board_for(player).pools()
        return pools[0] if pools else None

    def _land_on_pool(self, player, square):
        trigger = self._rule("pool_payout_trigger")
        if trigger == "on_landing" or (trigger == "on_stakeholder_landing" and square.stake_of(player.name)):
            self._pay_out_pool(square, player)
        self._offer_stake(player, square)

    def _pay_out_pool(self, square, lander):
        """Share the pot among the square's stakeholders (still in the game):
        by stake (each stake earns an equal cut, so unsold stakes' cuts stay
        in the pot) or equally per stakeholder, as the rule set says."""
        pot = square.pot
        counts = {}  # player name -> number of stakes held
        for stake in square.stakes:
            holder = self.get_player(stake["player"])
            if holder is not None and holder.in_game:
                counts[holder.name] = counts.get(holder.name, 0) + 1
        if not pot or not counts:
            return
        if self._rule("pool_payout_split") == "equal":
            payouts = [(self.get_player(n), pot // len(counts)) for n in counts]
        else:  # by_stake
            max_stakes = square.attributes["max_stakes"]
            payouts = [(self.get_player(n), pot * c // max_stakes) for n, c in counts.items()]
        paid = 0
        parts = []
        for holder, amount in payouts:
            if amount <= 0:
                continue
            holder.money += amount
            paid += amount
            parts.append(f"{holder.name} {money(amount)}")
            self._event("pool_payout", holder,
                        details=f"square={square.name}; amount={amount}; triggered_by={lander.name}")
        square.attributes["pot"] = pot - paid
        if paid:
            left = f" ({money(pot - paid)} stays in the pot)" if pot - paid else ""
            self._say(f"{lander.name} landed on {square.name}: the pot pays out "
                      f"{', '.join(parts)}{left}.")

    @staticmethod
    def _stake_percent(shares, max_stakes):
        percent = shares * 100 / max_stakes
        return int(percent) if percent == int(percent) else round(percent, 2)

    def held_percent(self, square, name):
        """Total percentage of a pooled square held by ``name``."""
        return self._stake_percent(len(square.stakes_held(name)), square.attributes["max_stakes"])

    def _free_stakes(self, square):
        """Numbers of the stakes still owned by the bank."""
        taken = {stake["stake"] for stake in square.stakes}
        return [n for n in range(1, square.attributes["max_stakes"] + 1) if n not in taken]

    def _add_stake(self, square, name, number=None):
        """Give ``name`` stake ``number`` (default: the lowest unsold one)."""
        free = self._free_stakes(square)
        if not free:
            raise GameError("sold_out", f"Every stake in {square.name} is taken.")
        number = number if number in free else free[0]
        entry = {"player": name, "stake": number,
                 "percent": self._stake_percent(1, square.attributes["max_stakes"])}
        stakes = square.attributes.setdefault("stakes", [])
        stakes.append(entry)
        stakes.sort(key=lambda st: st["stake"])
        return entry

    def _add_shares(self, square, name, shares):
        """Give ``name`` several of the unsold stakes."""
        for _ in range(shares):
            self._add_stake(square, name)

    def _offer_stake(self, player, square):
        free = self._free_stakes(square)
        if not free:
            return
        buy_in = square.attributes["buy_in"]
        if not self._may_buy(player, square, buy_in):
            return
        percent = self._stake_percent(1, square.attributes["max_stakes"])
        self.pending_decision = {
            "type": "buy_stake",
            "player": player.name,
            "board_id": player.position.board_id,
            "index": player.position.index,
            "square": square.name,
            "price": buy_in,
            "stake": free[0],
            "percent": percent,
            "stakes_left": len(free),
        }
        self.turn_state = TurnState.AWAITING_DECISION
        self._say(f"{player.name} can buy stake {free[0]} ({percent}%) in {square.name} "
                  f"for {money(buy_in)}.")

    def _buy_stake(self, player, square):
        buy_in = square.attributes["buy_in"]
        if player.money < buy_in:
            raise GameError("cant_afford", f"You can't afford a stake in {square.name}.")
        player.money -= buy_in
        entry = self._add_stake(square, player.name)
        held = self.held_percent(square, player.name)
        self._say(f"{player.name} bought stake {entry['stake']} in {square.name} for "
                  f"{money(buy_in)} and now holds {held}%.")
        self._event("stake_purchased", player,
                    details=f"square={square.name}; stake={entry['stake']}; price={buy_in}; held={held}")

    def stake_sell_value(self, square):
        """Refund for selling one stake back to the bank."""
        return square.attributes.get("buy_in", 0) * self._rule("pool_sell_back_percent") // 100

    def _stake_entry(self, owner_name, square, number):
        """The stake ``number`` in ``square`` held by ``owner_name``."""
        for stake in square.stakes_held(owner_name):
            if number is None or stake["stake"] == number:
                return stake
        if number is None:
            raise GameError("not_owner", f"{owner_name} doesn't hold a stake in {square.name}.")
        raise GameError("not_owner", f"{owner_name} doesn't hold stake {number} in {square.name}.")

    def sell_stake(self, name, board_id, index, stake=None):
        """Sell one stake in a pooled square back to the bank, which makes it
        available for someone else to buy. ``stake`` is the stake number
        (default: the player's lowest-numbered one)."""
        player = self._require_player(name)
        problem = self._manage_problem(player)
        if problem:
            raise GameError("not_allowed", problem)
        board = self.boards.get(board_id)
        if board is None or not 0 <= index < board.size or not board.square(index).pooled:
            raise GameError("bad_square", "That isn't a square with stakes.")
        square = board.square(index)
        entry = self._stake_entry(player.name, square, stake)
        square.attributes["stakes"].remove(entry)
        refund = self.stake_sell_value(square)
        player.money += refund
        held = self.held_percent(square, player.name)
        self._say(f"{player.name} sold stake {entry['stake']} in {square.name} back to the bank for "
                  f"{money(refund)} (now holds {held}%).")
        self._event("stake_sold", player,
                    details=f"square={square.name}; stake={entry['stake']}; refund={refund}; held={held}")

    def stakes_of(self, name):
        """[(board_id, square, stake entry)] for every stake ``name`` holds."""
        found = []
        for bid, board in self.boards.items():
            for sq in board.pools():
                for stake in sq.stakes_held(name):
                    found.append((bid, sq, stake))
        return found

    # -- cards -------------------------------------------------------------

    def _draw_card(self, player, square, depth):
        deck_name = square.type
        card = self.decks[deck_name].draw()
        if card is None:
            return
        self.last_card = {"player": player.name, "deck": deck_name, "label": square.name, "text": card.text}
        self._say(f"{player.name} drew {square.name}: \"{card.text}\"")
        self._event("card_drawn", player, details=f"deck={deck_name}; card={card.text}")
        self._apply_card(player, card, depth)

    def _apply_card(self, player, card, depth):
        p = card.params
        board = self.board_for(player)
        effect = card.effect

        if effect in ("move_to", "move_by", "move_to_nearest"):
            multiplier = 1
            if effect == "move_to":
                target = board.find_by_name(str(p.get("square", "")))
                if target is None:
                    return  # the square isn't on this board
                self._move_to_index(player, target)
            elif effect == "move_by":
                steps = int(p.get("steps", 0))
                if steps >= 0:
                    self._move_forward(player, steps)
                else:  # moving backwards never passes Go
                    player.position = Position(board.board_id, (player.position.index + steps) % board.size)
            else:
                target = self._nearest(board, player.position.index, p.get("type", "station"))
                if target is None:
                    return
                self._move_to_index(player, target)
                multiplier = int(p.get("rent_multiplier", 1))
            square = self.square_at(player.position)
            self._say(f"{player.name} moved to {square.name}.")
            if depth < MAX_CARD_CHAIN:
                self._resolve_landing(player, square, depth + 1, rent_multiplier=multiplier)
        elif effect == "collect":
            player.money += int(p.get("amount", 0))
        elif effect == "pay":
            self._pay(player, int(p.get("amount", 0)), None, card.text, category="fees")
        elif effect == "collect_from_each":
            for other in self.players_in_game():
                if other is not player:
                    self._pay(other, int(p.get("amount", 0)), player, card.text)
        elif effect == "pay_each":
            for other in self.players_in_game():
                if other is not player:
                    self._pay(player, int(p.get("amount", 0)), other, card.text)
        elif effect == "repairs":
            houses, hotels = self.building_counts(player.name)
            cost = houses * int(p.get("house", 0)) + hotels * int(p.get("hotel", 0))
            if cost:
                self._say(f"{player.name} owes {money(cost)} for {houses} house(s) and {hotels} hotel(s).")
                self._pay(player, cost, None, card.text, category="fees")
        elif effect == "go_to_jail":
            self._send_to_jail(player, "sent by a card")
        elif effect == "get_out_of_jail_free":
            player.jail_cards.append(card)

    @staticmethod
    def _nearest(board, start, square_type):
        for step in range(1, board.size + 1):
            idx = (start + step) % board.size
            if board.squares[idx].type == square_type:
                return idx
        return None

    # -- money, debt and bankruptcy ------------------------------------------

    def _pay(self, payer, amount, creditor=None, reason="", category=None):
        """Move ``amount`` from ``payer`` to ``creditor`` (None = the bank).

        ``category`` ("taxes", "fines" or "fees") marks bank payments that a
        pooled square may collect, if the rule set's pool_receives lists it.
        If the payer can't cover it, nothing moves and the amount is recorded
        as a debt; the payer must raise money or declare bankruptcy. Returns
        True if the payment went through.
        """
        if amount <= 0:
            return True
        if payer.money >= amount and not payer.debts:
            payer.money -= amount
            if creditor is not None:
                creditor.money += amount
            else:
                self._bank_receives(payer, amount, category)
            return True
        payer.debts.append({
            "creditor": creditor.name if creditor else None,
            "amount": amount,
            "reason": reason,
            "category": category,
        })
        to = creditor.name if creditor else "the bank"
        self._say(f"{payer.name} can't pay {money(amount)} to {to} ({reason}) "
                  f"and must raise the money or go bankrupt.")
        return False

    def _bank_receives(self, payer, amount, category):
        """Money paid to the bank: diverted into the pooled square's pot when
        the rule set says this kind of payment feeds the pool."""
        if not category or category not in self._rule("pool_receives"):
            return
        pool = self._pool_for(payer)
        if pool is None:
            return
        pool.attributes["pot"] = pool.pot + amount
        self._say(f"{money(amount)} goes into the {pool.name} pot (now {money(pool.pot)}).")

    def _open_debt_decision(self, player, roll_again=False, turn_start=False):
        creditors = sorted({d["creditor"] or "the bank" for d in player.debts})
        self.pending_decision = {
            "type": "debt",
            "player": player.name,
            "amount": player.debt_total,
            "creditors": creditors,
            "roll_again": roll_again,
            "turn_start": turn_start,
        }
        self.turn_state = TurnState.AWAITING_DECISION

    def _settle_debts(self, player):
        total = player.debt_total
        if player.money < total:
            raise GameError("cant_afford",
                            f"You need {money(total)} but have {money(player.money)}. "
                            "Sell buildings, mortgage or trade to raise money.")
        debts, player.debts = player.debts, []
        for debt in debts:
            player.money -= debt["amount"]
            creditor = self.get_player(debt["creditor"]) if debt["creditor"] else None
            if creditor is not None and creditor.in_game:
                creditor.money += debt["amount"]
            else:
                self._bank_receives(player, debt["amount"], debt.get("category"))
            to = creditor.name if creditor else "the bank"
            self._say(f"{player.name} paid {money(debt['amount'])} to {to} ({debt['reason']}).")
            self._event("debt_paid", player,
                        details=f"creditor={to}; amount={debt['amount']}; reason={debt['reason']}")

    def _declare_bankrupt(self, player):
        creditor_names = {d["creditor"] for d in player.debts}
        creditor = None
        if len(creditor_names) == 1:
            creditor = self.get_player(next(iter(creditor_names)))
            if creditor is not None and not creditor.in_game:
                creditor = None
        self._cancel_trades_with(player)
        if creditor is None:
            self._release_assets_to_bank(player)
            to = "the bank"
        else:
            self._transfer_assets(player, creditor)
            to = creditor.name
        player.money = 0
        player.debts = []
        player.bankrupt = True
        player.in_jail = False
        self.pending_decision = None
        self.eliminated.append(player.name)
        self._say(f"{player.name} is bankrupt! Their assets go to {to}.")
        self._event("bankrupt", player, details=f"creditor={to}")
        if self._check_for_winner():
            return
        if player is self.current_player:
            self._advance_turn()

    def _transfer_assets(self, player, creditor):
        """Bankruptcy to another player: buildings are sold to the bank and
        the creditor gets all cash, properties (mortgages and all), stakes
        and jail cards."""
        for bid, sq in self.owned_squares(player.name):
            player.money += self._building_refund(sq)
            sq.attributes.pop("houses", None)
            sq.attributes.pop("hotels", None)
            sq.set_owner(creditor.name)
        for bid, sq, stake in self.stakes_of(player.name):
            stake["player"] = creditor.name
        creditor.money += max(player.money, 0)
        creditor.jail_cards.extend(player.jail_cards)
        player.jail_cards = []

    def _release_assets_to_bank(self, player):
        """Return a player's properties (unmortgaged, unbuilt), stakes and jail
        cards to the bank."""
        for bid, sq in self.owned_squares(player.name):
            for key in ("stakes", "houses", "hotels", "mortgaged"):
                sq.attributes.pop(key, None)
        for bid, sq, stake in self.stakes_of(player.name):
            sq.attributes["stakes"].remove(stake)
        for card in player.jail_cards:
            self._return_card(card)
        player.jail_cards = []

    def _check_for_winner(self):
        """End the game if only one player is left standing."""
        remaining = self.players_in_game()
        if self.status == GameStatus.IN_PROGRESS and len(remaining) <= 1:
            self._finish(remaining[0] if remaining else None, "last player standing")
            return True
        return False

    # -- ownership, rent and net worth ---------------------------------------

    def owned_squares(self, owner_name, board_id=None, square_type=None):
        """All (board_id, Square) pairs wholly owned by ``owner_name``
        (pooled squares are held as stakes; see stakes_of)."""
        found = []
        for bid, board in self.boards.items():
            if board_id is not None and bid != board_id:
                continue
            for sq in board.squares:
                if sq.pooled or not _same(sq.owner, owner_name) or sq.owner is None:
                    continue
                if square_type is None or sq.type == square_type:
                    found.append((bid, sq))
        return found

    def owns_full_group(self, owner_name, board_id, group):
        members = self.boards[board_id].group(group)
        return bool(members) and all(_same(sq.owner, owner_name) for sq in members)

    def building_counts(self, owner_name):
        """(houses, hotels) owned by ``owner_name`` across all boards."""
        houses = hotels = 0
        for _, sq in self.owned_squares(owner_name, square_type="property"):
            houses += sq.houses
            hotels += sq.hotels
        return houses, hotels

    def rent_for(self, board_id, square, dice_total):
        """Rent due for landing on a wholly owned, unmortgaged ``square``."""
        owner = square.owner
        if not owner or square.mortgaged:
            return 0
        attrs = square.attributes
        if square.type == "property":
            if square.hotels:
                rents = square.int_list("hotel_rents")
                if rents:
                    return rents[min(square.hotels, len(rents)) - 1]
            if square.houses:
                rents = square.int_list("house_rents")
                if rents:
                    return rents[min(square.houses, len(rents)) - 1]
            rent = attrs.get("rent", 0)
            group = attrs.get("group")
            if group and self.owns_full_group(owner, board_id, group):
                rent *= self._rule("full_group_rent_multiplier")
            return rent
        count = len(self.owned_squares(owner, board_id, square.type))
        if square.type == "station":
            rents = square.int_list("rents") or square.int_list("rent")
            return rents[min(max(count, 1), len(rents)) - 1] if rents else 0
        if square.type == "utility":
            multipliers = square.int_list("dice_multipliers")
            return dice_total * multipliers[min(max(count, 1), len(multipliers)) - 1] if multipliers else 0
        return 0

    def mortgage_value(self, square):
        return square.attributes.get("price", 0) * self._rule("mortgage_percent") // 100

    def unmortgage_cost(self, square):
        value = self.mortgage_value(square)
        return value + (value * self._rule("unmortgage_interest_percent") + 99) // 100

    @staticmethod
    def hotel_cost(square):
        return square.attributes.get("hotel_cost", square.attributes.get("house_cost", 0))

    def sell_value(self, square, hotel=False):
        """Refund for selling one house (or hotel) back to the bank."""
        cost = self.hotel_cost(square) if hotel else square.attributes.get("house_cost", 0)
        return cost * self._rule("house_sell_percent") // 100

    def _building_refund(self, square):
        return square.houses * self.sell_value(square) + square.hotels * self.sell_value(square, hotel=True)

    def net_worth(self, player):
        """Money plus property value (mortgaged squares count for what is left
        after the mortgage), buildings at cost and stakes at their buy-in,
        minus unpaid debts."""
        worth = player.money - player.debt_total
        for _, sq in self.owned_squares(player.name):
            price = sq.attributes.get("price", 0)
            worth += price - self.mortgage_value(sq) if sq.mortgaged else price
            worth += sq.houses * sq.attributes.get("house_cost", 0) + sq.hotels * self.hotel_cost(sq)
        for _, sq, stake in self.stakes_of(player.name):
            worth += sq.attributes.get("buy_in", 0)
        return worth

    # -- buildings and mortgages ---------------------------------------------

    def _level(self, square):
        """Building level for even-building checks: houses, then each hotel
        counts one level above the most houses allowed."""
        if square.hotels:
            return self._rule("max_houses_per_property") + square.hotels
        return square.houses

    def _managed_square(self, player, board_id, index):
        board = self.boards.get(board_id)
        if board is None or not 0 <= index < board.size:
            raise GameError("bad_square", "No such square.")
        square = board.square(index)
        if square.type not in OWNABLE_TYPES or square.pooled or not _same(square.owner, player.name):
            raise GameError("not_owner", f"You don't own {square.name}.")
        return board, square

    def _manage_problem(self, player):
        """Why ``player`` can't manage property right now, or None."""
        if self.status != GameStatus.IN_PROGRESS:
            return "The game is not in progress."
        if not player.in_game:
            return "You are out of the game."
        if player is not self.current_player:
            return "You can only manage property on your turn."
        return None

    def _group_build_problem(self, player, board, square):
        """Checks shared by houses and hotels."""
        if square.type != "property":
            return "You can only build on properties."
        group = square.attributes.get("group")
        if not group or not self.owns_full_group(player.name, board.board_id, group):
            return "You need the whole colour group to build."
        if any(sq.mortgaged for sq in board.group(group)):
            return "Unmortgage the colour group before building."
        if self._level(square) > min(self._level(sq) for sq in board.group(group)):
            return "Build evenly: add to the other properties in the group first."
        if player.debts:
            return "Pay your debts before building."
        return None

    def _build_problem(self, player, board, square):
        problem = self._group_build_problem(player, board, square)
        if problem:
            return problem
        if square.hotels:
            return f"{square.name} has a hotel; build hotels instead."
        max_houses = self._rule("max_houses_per_property")
        if square.houses >= max_houses:
            return f"{square.name} already has the most houses allowed ({max_houses})."
        cost = square.attributes.get("house_cost", 0)
        if not cost:
            return f"{square.name} can't be built on."
        if player.money < cost:
            return f"You need {money(cost)} to build."
        return None

    def _hotel_problem(self, player, board, square):
        max_hotels = self._rule("max_hotels_per_property")
        if not max_hotels:
            return "Hotels aren't allowed in this rule set."
        problem = self._group_build_problem(player, board, square)
        if problem:
            return problem
        if square.hotels >= max_hotels:
            return f"{square.name} already has the most hotels allowed ({max_hotels})."
        needed = self._rule("houses_before_hotel")
        if not square.hotels and square.houses < needed:
            return f"You need {needed} houses on {square.name} before building a hotel."
        cost = self.hotel_cost(square)
        if not cost:
            return f"{square.name} can't be built on."
        if player.money < cost:
            return f"You need {money(cost)} to build a hotel."
        return None

    def _sell_problem(self, player, board, square):
        if square.type != "property" or not (square.houses or square.hotels):
            return f"{square.name} has nothing to sell."
        members = board.group(square.attributes.get("group")) or [square]
        if self._level(square) < max(self._level(sq) for sq in members):
            return "Sell evenly: sell from the other properties in the group first."
        return None

    def _mortgage_problem(self, player, board, square):
        if square.mortgaged:
            return f"{square.name} is already mortgaged."
        if square.type == "property":
            members = board.group(square.attributes.get("group")) or [square]
            if any(sq.houses or sq.hotels for sq in members):
                return "Sell the buildings in this colour group first."
        return None

    def _unmortgage_problem(self, player, board, square):
        if not square.mortgaged:
            return f"{square.name} is not mortgaged."
        if player.debts:
            return "Pay your debts before unmortgaging."
        if player.money < self.unmortgage_cost(square):
            return f"You need {money(self.unmortgage_cost(square))} to unmortgage."
        return None

    def _manage(self, name, board_id, index, check):
        player = self._require_player(name)
        problem = self._manage_problem(player)
        if problem:
            raise GameError("not_allowed", problem)
        board, square = self._managed_square(player, board_id, index)
        problem = check(player, board, square)
        if problem:
            raise GameError("not_allowed", problem)
        return player, square

    def build_house(self, name, board_id, index):
        player, square = self._manage(name, board_id, index, self._build_problem)
        cost = square.attributes["house_cost"]
        player.money -= cost
        square.attributes["houses"] = square.houses + 1
        self._say(f"{player.name} built a house on {square.name} for {money(cost)}.")
        self._event("house_built", player,
                    details=f"square={square.name}; houses={square.houses}; cost={cost}")

    def build_hotel(self, name, board_id, index):
        """Build a hotel. The first hotel replaces the property's houses
        (they go back to the bank); rule sets may allow several hotels."""
        player, square = self._manage(name, board_id, index, self._hotel_problem)
        cost = self.hotel_cost(square)
        player.money -= cost
        square.attributes["houses"] = 0
        square.attributes["hotels"] = square.hotels + 1
        self._say(f"{player.name} built a hotel on {square.name} for {money(cost)}.")
        self._event("hotel_built", player,
                    details=f"square={square.name}; hotels={square.hotels}; cost={cost}")

    def sell_house(self, name, board_id, index):
        """Sell the top building on a property: a hotel if it has one (the
        last hotel sold becomes houses_before_hotel houses again), otherwise
        a house."""
        player, square = self._manage(name, board_id, index, self._sell_problem)
        if square.hotels:
            refund = self.sell_value(square, hotel=True)
            square.attributes["hotels"] = square.hotels - 1
            if not square.hotels:
                square.attributes["houses"] = self._rule("houses_before_hotel")
            what = "a hotel"
        else:
            refund = self.sell_value(square)
            square.attributes["houses"] = square.houses - 1
            what = "a house"
        player.money += refund
        self._say(f"{player.name} sold {what} on {square.name} for {money(refund)}.")
        self._event("building_sold", player,
                    details=f"square={square.name}; sold={what[2:]}; houses={square.houses}; "
                            f"hotels={square.hotels}; refund={refund}")

    def mortgage(self, name, board_id, index):
        player, square = self._manage(name, board_id, index, self._mortgage_problem)
        value = self.mortgage_value(square)
        square.attributes["mortgaged"] = True
        player.money += value
        self._say(f"{player.name} mortgaged {square.name} for {money(value)}.")
        self._event("mortgaged", player, details=f"square={square.name}; amount={value}")

    def unmortgage(self, name, board_id, index):
        player, square = self._manage(name, board_id, index, self._unmortgage_problem)
        cost = self.unmortgage_cost(square)
        square.attributes.pop("mortgaged", None)
        player.money -= cost
        self._say(f"{player.name} unmortgaged {square.name} for {money(cost)}.")
        self._event("unmortgaged", player, details=f"square={square.name}; amount={cost}")

    def property_actions(self, player):
        """What ``player`` may do with each square they own, for the UI:
        [{"board_id", "index", "can_build", "can_build_hotel", ...}]."""
        manage = self._manage_problem(player)
        actions = []
        for bid, sq in self.owned_squares(player.name):
            board = self.boards[bid]
            actions.append({
                "board_id": bid,
                "index": sq.index,
                "can_build": not manage and not self._build_problem(player, board, sq),
                "can_build_hotel": not manage and not self._hotel_problem(player, board, sq),
                "can_sell": not manage and not self._sell_problem(player, board, sq),
                "can_mortgage": not manage and not self._mortgage_problem(player, board, sq),
                "can_unmortgage": not manage and not self._unmortgage_problem(player, board, sq),
                "tradeable": not self._trade_square_problem(player, board, sq),
                "build_cost": sq.attributes.get("house_cost", 0),
                "hotel_cost": self.hotel_cost(sq),
                "sell_value": self.sell_value(sq, hotel=bool(sq.hotels)),
                "mortgage_value": self.mortgage_value(sq),
                "unmortgage_cost": self.unmortgage_cost(sq),
            })
        # Stakes in pooled squares: they can be sold back or traded.
        for bid, sq, stake in self.stakes_of(player.name):
            actions.append({
                "board_id": bid,
                "index": sq.index,
                "stake": stake["stake"],
                "percent": stake["percent"],
                "can_sell_stake": not manage,
                "stake_sell_value": self.stake_sell_value(sq),
                "tradeable": not self._trade_square_problem(player, self.boards[bid], sq, stake["stake"]),
            })
        return actions

    # -- trading -----------------------------------------------------------

    def _trade_square_problem(self, owner, board, square, stake=None):
        if square.pooled:
            # Stakes are traded one by one, by stake number.
            if stake is None:
                return f"Choose which stake in {square.name} to trade."
            if not any(st["stake"] == stake for st in square.stakes_held(owner.name)):
                return f"{owner.name} doesn't hold stake {stake} in {square.name}."
            return None
        if square.type not in OWNABLE_TYPES or not _same(square.owner, owner.name):
            return f"{owner.name} doesn't own {square.name}."
        if square.type == "property":
            members = board.group(square.attributes.get("group")) or [square]
            if any(sq.houses or sq.hotels for sq in members):
                return f"Sell the buildings in {square.name}'s colour group before trading it."
        return None

    def _trade_squares(self, owner, positions):
        """Resolve trade positions ([board_id, index] for a property, or
        [board_id, index, stake] for a stake) into (square, stake) pairs."""
        items = []
        for pos in positions:
            board_id, index = pos[0], pos[1]
            stake = pos[2] if len(pos) > 2 else None
            board = self.boards.get(board_id)
            if board is None or not 0 <= index < board.size:
                raise GameError("bad_trade", "Invalid square in trade.")
            square = board.square(index)
            problem = self._trade_square_problem(owner, board, square, stake)
            if problem:
                raise GameError("bad_trade", problem)
            items.append((square, stake if square.pooled else None))
        return items

    def _validate_trade(self, trade):
        """Check a trade can happen right now. Returns (giver, taker,
        give_squares, get_squares)."""
        giver = self.get_player(trade["from"])
        taker = self.get_player(trade["to"])
        if giver is None or taker is None or not giver.in_game or not taker.in_game:
            raise GameError("bad_trade", "Both players must still be in the game.")
        give = self._trade_squares(giver, trade["give_squares"])
        get = self._trade_squares(taker, trade["get_squares"])
        if giver.money < trade["give_money"]:
            raise GameError("bad_trade", f"{giver.name} doesn't have {money(trade['give_money'])}.")
        if taker.money < trade["get_money"]:
            raise GameError("bad_trade", f"{taker.name} doesn't have {money(trade['get_money'])}.")
        return giver, taker, give, get

    def describe_trade(self, trade):
        def label(pos):
            sq = self.square_at(Position(pos[0], pos[1]))
            if sq.pooled and len(pos) > 2:
                pct = self._stake_percent(1, sq.attributes["max_stakes"])
                return f"{sq.name} stake {pos[2]} ({pct}%)"
            return sq.name

        def side(amount, positions, owner):
            items = [label(pos) for pos in positions]
            if amount:
                items.append(money(amount))
            return " + ".join(items)
        give = side(trade["give_money"], trade["give_squares"], trade["from"])
        get = side(trade["get_money"], trade["get_squares"], trade["to"])
        if not get:
            return f"{trade['from']} gives {give} to {trade['to']}"
        if not give:
            return f"{trade['from']} asks {trade['to']} for {get}"
        return f"{trade['from']} gives {give} for {trade['to']}'s {get}"

    def propose_trade(self, name, to, give_money=0, give_squares=(), get_money=0, get_squares=()):
        """Offer a trade to another player. Trades can be proposed and
        answered at any time during the game."""
        self._require_in_progress()
        giver = self._require_player(name)
        taker = self.get_player(to)
        if taker is None or taker is giver:
            raise GameError("bad_trade", "Choose another player to trade with.")
        try:
            give_money, get_money = int(give_money or 0), int(get_money or 0)
        except (TypeError, ValueError):
            raise GameError("bad_trade", "Money amounts must be whole numbers.") from None
        if give_money < 0 or get_money < 0:
            raise GameError("bad_trade", "Money amounts can't be negative.")
        try:
            give_list = [[int(v) for v in p[:3]] for p in give_squares or ()]
            get_list = [[int(v) for v in p[:3]] for p in get_squares or ()]
        except (TypeError, ValueError):
            raise GameError("bad_trade", "Invalid square in trade.") from None
        for pos in give_list + get_list:
            if len(pos) < 2:
                raise GameError("bad_trade", "Invalid square in trade.")
        if len({tuple(p) for p in give_list + get_list}) != len(give_list + get_list):
            raise GameError("bad_trade", "The same item is in the trade twice.")
        trade = {
            "id": self._next_trade_id,
            "from": giver.name,
            "to": taker.name,
            "give_money": give_money,
            "give_squares": give_list,
            "get_money": get_money,
            "get_squares": get_list,
        }
        if not (give_money or get_money or give_list or get_list):
            raise GameError("bad_trade", "A trade needs something in it.")
        self._validate_trade(trade)
        self._next_trade_id += 1
        trade["summary"] = self.describe_trade(trade)
        self.trades.append(trade)
        self._say(f"{giver.name} offered {taker.name} a trade: {trade['summary']}.")
        self._event("trade_proposed", giver, details=trade["summary"])
        return trade

    def _find_trade(self, trade_id):
        for trade in self.trades:
            if trade["id"] == trade_id:
                return trade
        raise GameError("bad_trade", "That trade is no longer open.")

    def respond_trade(self, name, trade_id, accept):
        self._require_in_progress()
        player = self._require_player(name)
        trade = self._find_trade(trade_id)
        if not _same(trade["to"], player.name):
            raise GameError("bad_trade", "That trade isn't addressed to you.")
        if not accept:
            self.trades.remove(trade)
            self._say(f"{player.name} rejected {trade['from']}'s trade.")
            self._event("trade_rejected", player, details=trade["summary"])
            return
        giver, taker, give, get = self._validate_trade(trade)
        self.trades.remove(trade)
        for sq, stake in give:
            self._transfer_square(sq, stake, giver.name, taker.name)
        for sq, stake in get:
            self._transfer_square(sq, stake, taker.name, giver.name)
        giver.money += trade["get_money"] - trade["give_money"]
        taker.money += trade["give_money"] - trade["get_money"]
        self._say(f"{taker.name} accepted the trade: {trade['summary']}.")
        self._event("trade_accepted", taker, details=trade["summary"])

    def _transfer_square(self, square, stake, from_name, to_name):
        if square.pooled:
            self._stake_entry(from_name, square, stake)["player"] = to_name
        else:
            square.set_owner(to_name)

    def cancel_trade(self, name, trade_id):
        self._require_in_progress()
        player = self._require_player(name)
        trade = self._find_trade(trade_id)
        if not _same(trade["from"], player.name):
            raise GameError("bad_trade", "Only the player who offered a trade can cancel it.")
        self.trades.remove(trade)
        self._say(f"{player.name} withdrew their trade offer to {trade['to']}.")

    def _cancel_trades_with(self, player):
        self.trades = [t for t in self.trades
                       if not _same(player.name, t["from"]) and not _same(player.name, t["to"])]

    # -- ending ------------------------------------------------------------

    def end(self, requested_by=None):
        """End the game (host only, unless requested_by is None = system).
        The player with the highest net worth wins."""
        if requested_by is not None and not self.is_host(requested_by):
            raise GameError("not_host", "Only the host can end the game.")
        if self.status == GameStatus.ENDED:
            raise GameError("ended", "The game has already ended.")
        if self.status == GameStatus.LOBBY:
            self.status = GameStatus.ENDED
            self.turn_state = TurnState.TURN_OVER
            self._say("The game has ended.")
            return
        standings = self.standings()
        winner = standings[0] if standings and standings[0].in_game else None
        self._finish(winner, "highest net worth")

    def _finish(self, winner, reason):
        self.status = GameStatus.ENDED
        self.turn_state = TurnState.TURN_OVER
        self.pending_decision = None
        self.trades = []
        self.winner = winner.name if winner else None
        if winner:
            self._say(f"The game has ended. {winner.name} wins ({reason})!")
        else:
            self._say("The game has ended.")
        for position, p in enumerate(self.standings(), start=1):
            if p is winner:
                result = "winner"
            elif p.bankrupt:
                result = "bankrupt"
            elif p.left:
                result = "left"
            else:
                result = "finished"
            self._event("game_ended", p, details=(
                f"net_worth={self.net_worth(p)}; position={position}; result={result}; "
                f"properties={len(self.owned_squares(p.name))}; stakes={len(self.stakes_of(p.name))}; "
                f"journeys={p.attributes.get('journeys', 0)}; ruleset={self.ruleset.id}"))

    def standings(self):
        """Finishing order: players still in the game by net worth, then
        eliminated players, most recently eliminated first."""
        playing = sorted(self.players_in_game(), key=lambda p: (-self.net_worth(p), p.join_order))
        out = [self.get_player(name) for name in reversed(self.eliminated)]
        seen = {p.name for p in playing + out}
        # Players who left in the lobby phase or were never eliminated.
        rest = [p for p in self.players if p.name not in seen]
        return playing + out + rest

    # -- serialisation -----------------------------------------------------

    def ruleset_summary(self):
        """Key values of this game's rule set, for the lobby and game page."""
        r = self._rule
        yes_no = {True: "Yes", False: "No"}
        rows = [
            ("Starting money", money(r("starting_money"))),
            ("Go salary", money(r("go_salary"))),
            ("Jail fine", money(r("jail_fine"))),
            ("Players", f"{r('min_players')}-{r('max_players')}"),
            ("Houses per property", str(r("max_houses_per_property"))),
            ("Houses before a hotel", str(r("houses_before_hotel"))),
            ("Hotels per property", str(r("max_hotels_per_property"))),
            ("Doubles before jail", str(r("doubles_before_jail"))),
            ("Lap before buying", yes_no[r("must_lap_before_buying")]),
            ("Auctions", f"Unbought properties are auctioned (opening bid {money(r('auction_min_bid'))}, "
                         f"closes {r('auction_seconds')}s after the last bid)"
             if r("auction_enabled") else "No"),
        ]
        if len(self.boards) > 1:
            rows.append(("Boards", ", ".join(
                f"{b.name} ({b.size} squares, Go {money(self.go_salary_for(b))})"
                for _, b in sorted(self.boards.items()))))
            rows.append(("Train tickets", ", ".join(
                f"{money(self.ticket_price(bid))} to {b.name}" for bid, b in sorted(self.boards.items()))))
            rows.append(("Travel", "Choose any station on another board" if r("choose_destination") else
                         "Automatic: stations take you one board inward, and back out from the centre"))
        pools = [sq for board in self.boards.values() for sq in board.pools()]
        for sq in pools:
            feeds = ", ".join(r("pool_receives")) or "nothing"
            trigger = {"on_landing": "whenever anyone lands",
                       "on_stakeholder_landing": "when a stakeholder lands"}[r("pool_payout_trigger")]
            split = {"by_stake": "by stake", "equal": "equally"}[r("pool_payout_split")]
            rows.append((sq.name, f"{sq.attributes['max_stakes']} stakes at "
                                  f"{money(sq.attributes['buy_in'])} (sell back for "
                                  f"{money(self.stake_sell_value(sq))}); collects {feeds}; "
                                  f"pays out {trigger}, split {split}"))
        return [{"label": label, "value": value} for label, value in rows]

    # -- saving and restoring -----------------------------------------------

    # Plain game fields copied as they are into a snapshot.
    _SNAPSHOT_FIELDS = (
        "join_code", "rules", "status", "host_name", "current_index", "turn_state", "turn_number",
        "last_roll", "last_card", "pending_decision", "trades", "_next_trade_id", "eliminated",
        "winner", "created_at", "turn_activity_at", "turn_timer", "rule_changes", "log",
    )

    def snapshot(self):
        """Everything needed to rebuild this game later, as JSON-safe data.
        The rule set itself (boards, cards) is saved by the caller."""
        data = {key: copy.deepcopy(getattr(self, key)) for key in self._SNAPSHOT_FIELDS}
        players = []
        for p in self.players:
            entry = dataclasses.asdict(p)
            entry["position"] = p.position.to_dict()
            players.append(entry)
        data["players"] = players
        data["squares"] = {str(bid): [copy.deepcopy(sq.attributes) for sq in board.squares]
                           for bid, board in self.boards.items()}
        data["decks"] = {name: [dataclasses.asdict(c) for c in deck.cards]
                         for name, deck in self.decks.items()}
        return data

    @classmethod
    def restore(cls, data, ruleset, now=None):
        """Rebuild a game from :meth:`snapshot` data and the rule set it was
        played with. Every player starts disconnected until they rejoin."""
        game = cls(data["join_code"], ruleset)
        for key in cls._SNAPSHOT_FIELDS:
            if key in data:
                setattr(game, key, copy.deepcopy(data[key]))
        game.players = []
        for entry in data["players"]:
            entry = dict(entry)
            entry["position"] = Position(**entry["position"])
            entry["jail_cards"] = [Card(**c) for c in entry.get("jail_cards", [])]
            player = Player(**entry)
            if player.in_game:
                player.connected = False
                player.disconnected_since = time.time() if now is None else now
            game.players.append(player)
        for bid, squares in data["squares"].items():
            board = game.boards[int(bid)]
            if len(squares) != len(board.squares):
                raise ValueError(f"saved board {bid} has {len(squares)} squares, expected {len(board.squares)}")
            for square, attributes in zip(board.squares, squares):
                square.attributes = copy.deepcopy(attributes)
        for name, cards in data.get("decks", {}).items():
            if name in game.decks:
                game.decks[name].cards = [Card(**c) for c in cards]
        if game.pending_decision and game.pending_decision["type"] == "auction":
            # Give everyone a fresh auction timer after the restart.
            game.pending_decision["ends_at"] = (time.time() if now is None else now) + \
                game.pending_decision["seconds"]
        if game.turn_activity_at is not None:
            game.turn_activity_at = time.time() if now is None else now
        return game

    def to_dict(self):
        current = self.current_player
        players = []
        for p in self.players:
            data = p.to_dict()
            data["properties"] = [
                {"board_id": bid, "index": sq.index} for bid, sq in self.owned_squares(p.name)
            ]
            data["stakes"] = [
                {"board_id": bid, "index": sq.index, "stake": stake["stake"], "percent": stake["percent"]}
                for bid, sq, stake in self.stakes_of(p.name)
            ]
            data["property_actions"] = self.property_actions(p)
            data["net_worth"] = self.net_worth(p)
            players.append(data)
        return {
            "join_code": self.join_code,
            "status": self.status,
            "host": self.host_name,
            "players": players,
            "current_player": current.name if current and self.status == GameStatus.IN_PROGRESS else None,
            "turn_state": self.turn_state,
            "turn_number": self.turn_number,
            "turn_activity_at": self.turn_activity_at,
            "last_roll": self.last_roll,
            "last_card": self.last_card,
            "pending_decision": self.pending_decision,
            "trades": [dict(t) for t in self.trades],
            "boards": {str(bid): b.to_dict() for bid, b in self.boards.items()},
            "ruleset": {
                "id": self.ruleset.id,
                "name": self.ruleset.name,
                "description": self.ruleset.description,
                "summary": self.ruleset_summary(),
                "values": dict(self.rules),
                "changed": sorted(self.rule_changes),
                "board_count": len(self.boards),
            },
            "turn_timer": self.turn_timer,
            "min_players": self._rule("min_players"),
            "max_players": self._rule("max_players"),
            "rules": {
                "jail_fine": self._rule("jail_fine"),
                "max_jail_turns": self._rule("max_jail_turns"),
                "max_houses_per_property": self._rule("max_houses_per_property"),
                "max_hotels_per_property": self._rule("max_hotels_per_property"),
                "houses_before_hotel": self._rule("houses_before_hotel"),
                "must_lap_before_buying": self._rule("must_lap_before_buying"),
                "ticket_prices": self._rule("ticket_prices"),
                "choose_destination": self._rule("choose_destination"),
            },
            "winner": self.winner,
            "standings": [
                {"name": p.name, "net_worth": self.net_worth(p), "bankrupt": p.bankrupt, "left": p.left}
                for p in self.standings()
            ] if self.status == GameStatus.ENDED else None,
            "log": self.log[-50:],
        }
