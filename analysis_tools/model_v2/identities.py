"""Stable player and schedule identities for the KBO V2 model."""

from collections.abc import Mapping
from dataclasses import FrozenInstanceError
from datetime import date, datetime
import json
from pathlib import Path
import re
from threading import Lock
from types import MappingProxyType
from typing import Any
import unicodedata


class IdentityError(ValueError):
    """Base class for stable identity lookup and locking failures."""


class IdentityNotFound(IdentityError):
    """Raised when supplied identity criteria identify no known record."""


class IdentityConflict(IdentityError):
    """Raised when supplied identity criteria are ambiguous or inconsistent."""


class PlayerIdentity:
    """A stable player value with detached immutable public fields.

    Normal mutation and writes to public fields are rejected. As with other pure
    Python value objects, hostile writes to private slots via
    ``object.__setattr__`` are outside this in-process immutability guarantee.
    """

    __slots__ = (
        "_stable_id",
        "_name",
        "_team_id",
        "_role",
        "_aliases",
        "_external_ids",
    )

    def __init__(
        self,
        stable_id: str,
        name: str,
        team_id: str,
        role: str,
        aliases: tuple[str, ...],
        external_ids: Mapping[str, str],
    ) -> None:
        stable_id = _safe_id(stable_id, "stable ID")
        name = _display_text(name, "player name", _MAX_NAME_LENGTH)
        team_id = _safe_id(team_id, "team ID")
        role = _normalize_text(role, "role", _MAX_ROLE_LENGTH)
        if type(aliases) is not tuple:
            raise TypeError("aliases must be a tuple")
        if len(aliases) > _MAX_ALIASES_PER_PLAYER:
            raise ValueError("alias count exceeds maximum")
        normalized_aliases: list[str] = []
        seen_names = {_normalize_text(name, "player name", _MAX_NAME_LENGTH)}
        for alias in aliases:
            if type(alias) is not str:
                raise TypeError("aliases must contain only strings")
            normalized_alias = _display_text(alias, "player alias", _MAX_NAME_LENGTH)
            normalized_alias_key = _normalize_text(
                normalized_alias, "player alias", _MAX_NAME_LENGTH
            )
            if normalized_alias_key in seen_names:
                raise ValueError("duplicate alias on player record")
            seen_names.add(normalized_alias_key)
            normalized_aliases.append(normalized_alias)

        if not isinstance(external_ids, Mapping) or not external_ids:
            raise TypeError("external_ids must be a mapping")
        if len(external_ids) > _MAX_EXTERNAL_IDS_PER_PLAYER:
            raise ValueError("external ID count exceeds maximum")
        copied_external_ids: dict[str, str] = {}
        for source, external_id in external_ids.items():
            normalized_source = _normalize_source(source)
            if normalized_source in copied_external_ids:
                raise ValueError("duplicate normalized external source")
            copied_external_ids[normalized_source] = _normalize_external_id(external_id)
        object.__setattr__(self, "_stable_id", stable_id)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_team_id", team_id)
        object.__setattr__(self, "_role", role)
        object.__setattr__(self, "_aliases", tuple(normalized_aliases))
        object.__setattr__(self, "_external_ids", MappingProxyType(copied_external_ids))

    @property
    def stable_id(self) -> str:
        return self._stable_id

    @property
    def name(self) -> str:
        return self._name

    @property
    def team_id(self) -> str:
        return self._team_id

    @property
    def role(self) -> str:
        return self._role

    @property
    def aliases(self) -> tuple[str, ...]:
        return self._aliases

    @property
    def external_ids(self) -> Mapping[str, str]:
        return self._external_ids

    def __eq__(self, other: object) -> bool:
        if type(other) is not PlayerIdentity:
            return NotImplemented
        return (
            self._stable_id,
            self._name,
            self._team_id,
            self._role,
            self._aliases,
            self._external_ids,
        ) == (
            other._stable_id,
            other._name,
            other._team_id,
            other._role,
            other._aliases,
            other._external_ids,
        )

    def __repr__(self) -> str:
        return (
            "PlayerIdentity("
            f"stable_id={self._stable_id!r}, name={self._name!r}, "
            f"team_id={self._team_id!r}, role={self._role!r}, "
            f"aliases={self._aliases!r}, external_ids={self._external_ids!r})"
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise FrozenInstanceError("PlayerIdentity is immutable")

    def __delattr__(self, name: str) -> None:
        raise FrozenInstanceError("PlayerIdentity is immutable")


class GameIdentity:
    """An immutable KST schedule value for one game.

    Normal mutation and writes to public fields are rejected. Hostile reflective
    writes to private slots via ``object.__setattr__`` are unsupported.
    """

    __slots__ = ("_game_id", "_game_date", "_home_team_id", "_away_team_id")

    def __init__(
        self,
        game_id: str,
        game_date: date,
        home_team_id: str,
        away_team_id: str,
    ) -> None:
        game_id = _safe_id(game_id, "game ID")
        if type(game_date) is not date:
            raise ValueError("game date must be a date")
        home_team_id = _safe_id(home_team_id, "home team ID")
        away_team_id = _safe_id(away_team_id, "away team ID")
        if home_team_id == away_team_id:
            raise ValueError("home and away team IDs must differ")
        game_id_date, encoded_home_team_id, encoded_away_team_id = _game_id_components(
            game_id
        )
        if game_id_date != game_date:
            raise ValueError("game ID game date does not match game date")
        if (
            encoded_home_team_id != home_team_id
            or encoded_away_team_id != away_team_id
        ):
            raise ValueError("game ID teams do not match home/away orientation")
        object.__setattr__(self, "_game_id", game_id)
        object.__setattr__(self, "_game_date", game_date)
        object.__setattr__(self, "_home_team_id", home_team_id)
        object.__setattr__(self, "_away_team_id", away_team_id)

    @property
    def game_id(self) -> str:
        return self._game_id

    @property
    def game_date(self) -> date:
        return self._game_date

    @property
    def home_team_id(self) -> str:
        return self._home_team_id

    @property
    def away_team_id(self) -> str:
        return self._away_team_id

    def __eq__(self, other: object) -> bool:
        if type(other) is not GameIdentity:
            return NotImplemented
        return (
            self._game_id,
            self._game_date,
            self._home_team_id,
            self._away_team_id,
        ) == (
            other._game_id,
            other._game_date,
            other._home_team_id,
            other._away_team_id,
        )

    def __repr__(self) -> str:
        return (
            "GameIdentity("
            f"game_id={self._game_id!r}, game_date={self._game_date!r}, "
            f"home_team_id={self._home_team_id!r}, "
            f"away_team_id={self._away_team_id!r})"
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise FrozenInstanceError("GameIdentity is immutable")

    def __delattr__(self, name: str) -> None:
        raise FrozenInstanceError("GameIdentity is immutable")


# Retained as the schedule-facing name used by the initial Task 5 contract.
ScheduleGame = GameIdentity


_REGISTRY_FIELDS = frozenset({"schema_version", "teams", "players", "games"})
_TEAM_FIELDS = frozenset({"team_id", "name"})
_PLAYER_FIELDS = frozenset(
    {"stable_id", "name", "team_id", "role", "aliases", "external_ids"}
)
_GAME_FIELDS = frozenset(
    {"game_id", "game_date", "home_team_id", "away_team_id"}
)

_MAX_REGISTRY_BYTES = 16 * 1024 * 1024
_MAX_TEAMS = 64
_MAX_PLAYERS = 20_000
_MAX_GAMES = 100_000
_MAX_ALIASES_PER_PLAYER = 32
_MAX_EXTERNAL_IDS_PER_PLAYER = 32
_MAX_NAME_LENGTH = 200
_MAX_ROLE_LENGTH = 64
_MAX_EXTERNAL_ID_LENGTH = 256
_RAW_TEXT_LENGTH_MULTIPLIER = 4
_ID_RE = re.compile(r"^(?:[A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9._:-]{0,126}[A-Za-z0-9])$")
_SOURCE_RE = re.compile(r"^(?:[a-z0-9]|[a-z0-9][a-z0-9._:-]{0,62}[a-z0-9])$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_GAME_ID_RE = re.compile(
    r"^(?P<date>\d{8})-"
    r"(?P<away>[A-Za-z0-9][A-Za-z0-9._:]*)-"
    r"(?P<home>[A-Za-z0-9][A-Za-z0-9._:]*?)"
    r"(?:-(?P<doubleheader>G[12]))?$"
)


class IdentityRegistry:
    """Indexes immutable public records and atomically locks schedule games.

    Runtime locks mutate only the private ``_locked_games`` mapping while held by
    ``_lock``. Reflective mutation of private registry slots is unsupported.
    """

    __slots__ = (
        "teams",
        "players",
        "_name_index",
        "_identity_index",
        "_team_index",
        "_role_index",
        "_external_index",
        "_locked_games",
        "_lock",
    )

    def __setattr__(self, name: str, value: Any) -> None:
        if name not in self.__slots__ or hasattr(self, name):
            raise AttributeError("IdentityRegistry attributes are immutable")
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        raise AttributeError("IdentityRegistry attributes are immutable")

    def __init__(
        self,
        teams: Mapping[str, str],
        players: Mapping[str, PlayerIdentity],
        name_index: Mapping[str, frozenset[str]],
        identity_index: Mapping[tuple[str, str, str], frozenset[str]],
        team_index: Mapping[str, frozenset[str]],
        role_index: Mapping[str, frozenset[str]],
        external_index: Mapping[tuple[str, str], str],
        games: tuple[ScheduleGame, ...],
    ) -> None:
        self.teams = MappingProxyType(dict(teams))
        self.players = MappingProxyType(dict(players))
        self._name_index = MappingProxyType(dict(name_index))
        self._identity_index = MappingProxyType(dict(identity_index))
        self._team_index = MappingProxyType(dict(team_index))
        self._role_index = MappingProxyType(dict(role_index))
        self._external_index = MappingProxyType(dict(external_index))
        self._locked_games = {game.game_id: game for game in games}
        self._lock = Lock()

    @classmethod
    def from_path(cls, path: Path) -> "IdentityRegistry":
        """Load a strict JSON registry, rejecting duplicate JSON object keys."""

        with Path(path).open("rb") as source:
            raw = source.read(_MAX_REGISTRY_BYTES + 1)
        if len(raw) > _MAX_REGISTRY_BYTES:
            raise ValueError("identity registry exceeds maximum size")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except UnicodeDecodeError as error:
            raise ValueError("identity registry must be UTF-8 JSON") from error
        except json.JSONDecodeError as error:
            raise ValueError("identity registry is not valid JSON") from error
        return cls.from_data(data)

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> "IdentityRegistry":
        """Build a registry from validated data without retaining caller objects."""

        registry = _object_with_fields(data, "registry", _REGISTRY_FIELDS)
        if registry["schema_version"] != 1 or type(registry["schema_version"]) is not int:
            raise ValueError("identity registry schema_version must be 1")

        teams_data = _required_list(registry["teams"], "teams", _MAX_TEAMS)
        players_data = _required_list(registry["players"], "players", _MAX_PLAYERS)
        games_data = _required_list(registry["games"], "games", _MAX_GAMES)
        if not teams_data or not players_data:
            raise ValueError("identity registry teams and players must not be empty")

        teams: dict[str, str] = {}
        for raw_team in teams_data:
            team = _object_with_fields(raw_team, "team", _TEAM_FIELDS)
            team_id = _safe_id(team["team_id"], "team ID")
            if team_id in teams:
                raise ValueError("duplicate team ID")
            teams[team_id] = _display_text(team["name"], "team name", _MAX_NAME_LENGTH)

        players: dict[str, PlayerIdentity] = {}
        name_index: dict[str, set[str]] = {}
        identity_index: dict[tuple[str, str, str], set[str]] = {}
        team_index: dict[str, set[str]] = {}
        role_index: dict[str, set[str]] = {}
        external_index: dict[tuple[str, str], str] = {}
        alias_owners: dict[str, str] = {}
        canonical_names: set[str] = set()
        for raw_player in players_data:
            player = _player_from_data(raw_player, teams)
            if player.stable_id in players:
                raise ValueError("duplicate stable ID")
            players[player.stable_id] = player

            normalized_canonical_name = _normalize_text(
                player.name, "player name", _MAX_NAME_LENGTH
            )
            if normalized_canonical_name in alias_owners:
                raise ValueError("normalized alias collides with canonical name")
            canonical_names.add(normalized_canonical_name)

            for alias in player.aliases:
                normalized_alias = _normalize_text(alias, "player alias", _MAX_NAME_LENGTH)
                if normalized_alias in canonical_names:
                    raise ValueError("normalized alias collides with canonical name")
                owner = alias_owners.get(normalized_alias)
                if owner is not None and owner != player.stable_id:
                    raise ValueError("normalized alias is assigned to multiple players")
                alias_owners[normalized_alias] = player.stable_id

            for player_name in (player.name, *player.aliases):
                normalized_name = _normalize_text(player_name, "player name", _MAX_NAME_LENGTH)
                name_index.setdefault(normalized_name, set()).add(player.stable_id)
                identity_index.setdefault(
                    (normalized_name, player.team_id, player.role), set()
                ).add(player.stable_id)

            team_index.setdefault(player.team_id, set()).add(player.stable_id)
            role_index.setdefault(player.role, set()).add(player.stable_id)

            for source, external_id in player.external_ids.items():
                key = (source, external_id)
                if key in external_index:
                    raise ValueError("external ID is assigned to multiple players")
                external_index[key] = player.stable_id

        games: list[ScheduleGame] = []
        game_ids: set[str] = set()
        for raw_game in games_data:
            game = _schedule_game_from_data(raw_game, teams)
            if game.game_id in game_ids:
                raise ValueError("duplicate schedule game ID")
            game_ids.add(game.game_id)
            games.append(game)

        return cls(
            teams,
            players,
            {key: frozenset(value) for key, value in name_index.items()},
            {key: frozenset(value) for key, value in identity_index.items()},
            {key: frozenset(value) for key, value in team_index.items()},
            {key: frozenset(value) for key, value in role_index.items()},
            external_index,
            tuple(games),
        )

    @property
    def locked_games(self) -> Mapping[str, ScheduleGame]:
        """Return an immutable snapshot of all current schedule locks."""

        with self._lock:
            return MappingProxyType(dict(self._locked_games))

    def resolve_stable_id(self, stable_id: str) -> PlayerIdentity:
        """Resolve only an explicitly supplied stable player ID."""

        stable_id = _safe_id(stable_id, "stable ID")
        player = self.players.get(stable_id)
        if player is None:
            raise IdentityNotFound("stable ID is not registered")
        return player

    def resolve_player(
        self,
        name: str,
        team_id: str | None = None,
        role: str | None = None,
        external_ids: Mapping[str, str] | None = None,
    ) -> str:
        """Resolve one player by intersecting every supplied identity criterion."""

        normalized_name = _normalize_text(name, "player name", _MAX_NAME_LENGTH)
        candidates = set(self._name_index.get(normalized_name, ()))

        normalized_team = None
        if team_id is not None:
            normalized_team = _safe_id(team_id, "team ID")
        normalized_role = None
        if role is not None:
            normalized_role = _normalize_text(role, "role", _MAX_ROLE_LENGTH)

        if external_ids is not None:
            external_candidates = self._resolve_external_ids(external_ids)
            if len(external_candidates) != 1:
                raise IdentityConflict("external IDs identify different players")
            stable_id = external_candidates.pop()
            player = self.players[stable_id]
            if (
                stable_id not in candidates
                or (normalized_team is not None and player.team_id != normalized_team)
                or (normalized_role is not None and player.role != normalized_role)
            ):
                raise IdentityConflict(
                    "external ID conflicts with supplied name, team, or role"
                )
            return stable_id

        if not candidates:
            raise IdentityNotFound("no player matches name")
        if normalized_team is not None and normalized_team not in self.teams:
            raise IdentityNotFound("team ID is not registered")
        if normalized_role is not None and normalized_role not in self._role_index:
            raise IdentityNotFound("role is not registered")

        if normalized_team is not None and normalized_role is not None:
            candidates = set(
                self._identity_index.get(
                    (normalized_name, normalized_team, normalized_role), ()
                )
            )
        elif normalized_team is not None:
            candidates.intersection_update(self._team_index.get(normalized_team, ()))
        elif normalized_role is not None:
            candidates.intersection_update(self._role_index[normalized_role])

        if not candidates:
            raise IdentityConflict("known identity criteria do not intersect")
        if len(candidates) != 1:
            raise IdentityConflict("multiple players match supplied criteria")
        return candidates.pop()

    def resolve_starter(
        self,
        name: str,
        scheduled_team_id: str,
        *,
        team_id: str | None = None,
        role: str | None = None,
        external_ids: Mapping[str, str] | None = None,
    ) -> str:
        """Resolve a starter and enforce its scheduled team and pitching role."""

        scheduled_team_id = _safe_id(scheduled_team_id, "scheduled starter team ID")
        if scheduled_team_id not in self.teams:
            raise IdentityNotFound("scheduled starter team is not registered")
        stable_id = self.resolve_player(name, team_id, role, external_ids)
        player = self.players[stable_id]
        if player.team_id != scheduled_team_id:
            raise IdentityConflict("player does not match scheduled starter team")
        if player.role not in {"pitcher", "starter"}:
            raise IdentityConflict("scheduled starter must have pitcher or starter role")
        return stable_id

    def lock_game(self, schedule_record: ScheduleGame | Mapping[str, Any]) -> ScheduleGame:
        """Revalidate and lock a schedule record; exact repeats return its lock."""

        if isinstance(schedule_record, ScheduleGame):
            game = _schedule_game_from_data(
                {
                    "game_id": schedule_record.game_id,
                    "game_date": schedule_record.game_date,
                    "home_team_id": schedule_record.home_team_id,
                    "away_team_id": schedule_record.away_team_id,
                },
                self.teams,
            )
        else:
            game = _schedule_game_from_data(schedule_record, self.teams)
        return self._lock_game(game)

    def validate_game(
        self,
        game_id: str,
        game_date: date,
        home_team_id: str,
        away_team_id: str,
    ) -> ScheduleGame:
        """Validate and lock a game identity from separately supplied fields."""

        return self.lock_game(
            {
                "game_id": game_id,
                "game_date": game_date,
                "home_team_id": home_team_id,
                "away_team_id": away_team_id,
            }
        )

    def _resolve_external_ids(self, external_ids: Mapping[str, str]) -> set[str]:
        if not isinstance(external_ids, Mapping) or not external_ids:
            raise ValueError("external IDs must be a non-empty mapping")
        if len(external_ids) > _MAX_EXTERNAL_IDS_PER_PLAYER:
            raise ValueError("external ID count exceeds maximum")

        candidates: set[str] = set()
        seen_sources: set[str] = set()
        for source, external_id in external_ids.items():
            normalized_source = _normalize_source(source)
            if normalized_source in seen_sources:
                raise ValueError("duplicate normalized external source")
            seen_sources.add(normalized_source)
            normalized_external_id = _normalize_external_id(external_id)
            stable_id = self._external_index.get(
                (normalized_source, normalized_external_id)
            )
            if stable_id is None:
                raise IdentityNotFound("external ID is not registered")
            candidates.add(stable_id)
        return candidates

    def _lock_game(self, game: ScheduleGame) -> ScheduleGame:
        with self._lock:
            existing = self._locked_games.get(game.game_id)
            if existing is None:
                self._locked_games[game.game_id] = game
                return game
            if existing != game:
                raise IdentityConflict("game ID is already locked to a different schedule")
            return existing


def _player_from_data(raw_player: Any, teams: Mapping[str, str]) -> PlayerIdentity:
    player = _object_with_fields(raw_player, "player", _PLAYER_FIELDS)
    stable_id = _safe_id(player["stable_id"], "stable ID")
    team_id = _safe_id(player["team_id"], "team ID")
    if team_id not in teams:
        raise IdentityNotFound("player team is not registered")
    name = _display_text(player["name"], "player name", _MAX_NAME_LENGTH)
    role = _normalize_text(player["role"], "role", _MAX_ROLE_LENGTH)

    raw_aliases = _required_list(
        player["aliases"], "player aliases", _MAX_ALIASES_PER_PLAYER
    )
    aliases: list[str] = []
    seen_names = {_normalize_text(name, "player name", _MAX_NAME_LENGTH)}
    for raw_alias in raw_aliases:
        alias = _display_text(raw_alias, "player alias", _MAX_NAME_LENGTH)
        normalized_alias = _normalize_text(alias, "player alias", _MAX_NAME_LENGTH)
        if normalized_alias in seen_names:
            raise ValueError("duplicate alias on player record")
        seen_names.add(normalized_alias)
        aliases.append(alias)

    raw_external_ids = player["external_ids"]
    if not isinstance(raw_external_ids, Mapping) or not raw_external_ids:
        raise ValueError("player external_ids must be a non-empty mapping")
    if len(raw_external_ids) > _MAX_EXTERNAL_IDS_PER_PLAYER:
        raise ValueError("external ID count exceeds maximum")
    external_ids: dict[str, str] = {}
    for raw_source, raw_external_id in raw_external_ids.items():
        source = _normalize_source(raw_source)
        if source in external_ids:
            raise ValueError("duplicate normalized external source")
        external_ids[source] = _normalize_external_id(raw_external_id)

    return PlayerIdentity(
        stable_id=stable_id,
        name=name,
        team_id=team_id,
        role=role,
        aliases=tuple(aliases),
        external_ids=external_ids,
    )


def _schedule_game_from_data(
    raw_game: Any, teams: Mapping[str, str]
) -> ScheduleGame:
    game = _object_with_fields(raw_game, "schedule game", _GAME_FIELDS)
    game_id = _safe_id(game["game_id"], "game ID")
    game_date = _game_date(game["game_date"])
    game_id_date, encoded_home_team_id, encoded_away_team_id = _game_id_components(
        game_id
    )
    if game_id_date != game_date:
        raise IdentityConflict("game ID game date does not match schedule date")
    home_team_id = _safe_id(game["home_team_id"], "home team ID")
    away_team_id = _safe_id(game["away_team_id"], "away team ID")
    if home_team_id not in teams or away_team_id not in teams:
        raise IdentityNotFound("schedule game team is not registered")
    if home_team_id == away_team_id:
        raise IdentityConflict("home and away team IDs must differ")
    if (
        encoded_home_team_id != home_team_id
        or encoded_away_team_id != away_team_id
    ):
        raise IdentityConflict("game ID teams do not match schedule home/away orientation")
    return ScheduleGame(game_id, game_date, home_team_id, away_team_id)


def _object_with_fields(
    value: Any, label: str, allowed_fields: frozenset[str]
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    if set(value) != allowed_fields:
        if set(value) - allowed_fields:
            raise ValueError(f"unknown {label} fields")
        raise ValueError(f"{label} is missing required fields")
    if not all(type(key) is str for key in value):
        raise ValueError(f"{label} fields must be strings")
    return value


def _required_list(value: Any, label: str, maximum: int) -> list[Any]:
    if type(value) is not list:
        raise ValueError(f"{label} must be an array")
    if len(value) > maximum:
        raise ValueError(f"{label} count exceeds maximum")
    return value


def _safe_id(value: Any, label: str) -> str:
    if type(value) is not str or not _ID_RE.fullmatch(value):
        raise ValueError(f"{label} must be a safe identifier")
    return value


def _display_text(value: Any, label: str, maximum: int) -> str:
    normalized = _clean_text(value, label, maximum)
    return normalized


def _normalize_text(value: Any, label: str, maximum: int) -> str:
    return _clean_text(value, label, maximum).casefold()


def _clean_text(value: Any, label: str, maximum: int) -> str:
    value = _raw_text(value, label, maximum)
    normalized = unicodedata.normalize("NFKC", value)
    if any(unicodedata.category(character).startswith("C") for character in normalized):
        raise ValueError(f"{label} must not contain control characters")
    normalized = " ".join(normalized.split())
    if not normalized or len(normalized) > maximum:
        raise ValueError(f"{label} has invalid length")
    return normalized


def _normalize_source(value: Any) -> str:
    source = _clean_text(value, "external source", 64).casefold()
    if not _SOURCE_RE.fullmatch(source):
        raise ValueError("external source must be a safe identifier")
    return source


def _normalize_external_id(value: Any) -> str:
    value = _raw_text(value, "external ID", _MAX_EXTERNAL_ID_LENGTH)
    normalized = value.strip()
    if any(unicodedata.category(character).startswith("C") for character in normalized):
        raise ValueError("external ID must not contain control characters")
    if not normalized or len(normalized) > _MAX_EXTERNAL_ID_LENGTH:
        raise ValueError("external ID has invalid length")
    return normalized


def _game_date(value: Any) -> date:
    if type(value) is date:
        return value
    if type(value) is not str or not _ISO_DATE_RE.fullmatch(value):
        raise ValueError("game date must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ValueError("game date is invalid") from error


def _raw_text(value: Any, label: str, maximum: int) -> str:
    if type(value) is not str:
        raise ValueError(f"{label} must be text")
    if len(value) > maximum * _RAW_TEXT_LENGTH_MULTIPLIER:
        raise ValueError(f"{label} exceeds raw length limit")
    return value


def _game_id_components(game_id: str) -> tuple[date, str, str]:
    match = _GAME_ID_RE.fullmatch(game_id)
    if match is None:
        raise ValueError("game ID must use YYYYMMDD-AWAY-HOME or YYYYMMDD-AWAY-HOME-G1/G2 format")
    try:
        game_date = datetime.strptime(match["date"], "%Y%m%d").date()
    except ValueError as error:
        raise ValueError("game ID starts with an invalid date") from error
    return game_date, match["home"], match["away"]


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


__all__ = [
    "GameIdentity",
    "IdentityConflict",
    "IdentityError",
    "IdentityNotFound",
    "IdentityRegistry",
    "PlayerIdentity",
    "ScheduleGame",
]
