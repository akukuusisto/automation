#!/usr/bin/env python3
"""OpenHands Cloud keepalive / one-canonical-conversation-per-repository.

Normal operation selects the newest conversation that still has a sandbox for
each repository. A conversation whose sandbox is genuinely gone (MISSING / not
found) stops being canonical, so a dead conversation cannot keep a repository
stuck in a permanent recovery loop; only when every candidate for a repository
is MISSING does loss recovery run.

Loop mode (--nudge-mode loop) never stops: there is no stop token. When an
agent runs out of work it is instructed to pick an important topic itself,
research it, and open a new pull request with the findings for a human to
review instead of ending the loop.

GitHub Actions logs and step summaries of a public repository are public, so
repository names, conversation titles and full conversation UUIDs are redacted
by default. Set OPENHANDS_VERBOSE=1 for full local output.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import sys
import time
from urllib.parse import urlparse

try:
    import requests
    from requests import HTTPError as RequestsHTTPError
    from requests import RequestException as RequestsRequestException
except ImportError:
    print("requests puuttuu. Asenna:\n  python -m pip install requests", file=sys.stderr)
    sys.exit(1)

API_CALLS = 0


def reset_api_calls():
    global API_CALLS
    API_CALLS = 0


def _api_get(url, **kwargs):
    global API_CALLS
    API_CALLS += 1
    return requests.get(url, **kwargs)


def _api_post(url, **kwargs):
    global API_CALLS
    API_CALLS += 1
    return requests.post(url, **kwargs)


def _api_patch(url, **kwargs):
    global API_CALLS
    API_CALLS += 1
    return requests.patch(url, **kwargs)


class ConversationNotFound(RuntimeError):
    """Raised only when OpenHands confirms that a conversation no longer exists."""


class StateFileError(RuntimeError):
    """Raised when the persisted state exists but cannot be trusted."""


# outcome-luokat: mik\u00e4 vaatii palautuksen, mik\u00e4 n\u00e4kyy ihmiselle
# Nudge-virhe ei ole menetetty conversation: sandbox voi olla RUNNING ja
# seuraava kierros voi lähettää nuden uudelleen. Siksi se ei laukaise
# recoveryä eikä korvaa tervettä conversationia. Vain oikeasti menetetty tai
# käyttökelvoton conversation (MISSING, not-found, stalled, starting-stuck,
# not-running) palautetaan.
RECOVERY_OUTCOMES = (
    "sandbox-missing",
    "not-found",
    "stalled",
    "starting-stuck",
    "resuming-stuck",
    "not-running",
)
TERMINAL_OUTCOMES = (
    "done",
    "stalled",
    "budget-exhausted",
    "sandbox-replaced",
    "replacement-failed",
)
NEEDS_HUMAN_OUTCOMES = {"confirmation"}
# Nämä ovat odotettuja välitiloja, jotka seuraava kierros ratkaisee. Ne
# näytetään yhteenvedossa, mutta eivät kaada ajoa: resume-pyyntö on lähtenyt ja
# sandbox on vielä STARTING, tai resume/nudge epäonnistui tilapäisesti ja
# yritetään uudelleen seuraavalla kierroksella.
IN_PROGRESS_OUTCOMES = {
    "starting",
    "resuming",
    "paused",
    "resumed",
    "idle-wait",
    "nudge-retry",
    "resume-retry",
    "replacement-start-skipped",
}
RETRY_OUTCOMES = {"nudge-retry", "resume-retry", "resuming"}
# Vain nämä lopputilat tarkoittavat että ketju ("stalled->...") todella palasi
# terveeksi. In progress- ja needs human -ketjut eivät ole "Recovered".
RECOVERED_OUTCOMES = {"nudged", "dry-nudge", "done", "running", "sandbox-replaced"}
AT_RISK_OUTCOMES = {
    "stalled",
    "nudge-failed",
    "nudge-retry-stuck",
    "resume-retry-stuck",
    "replacement-failed",
    "http-error",
    "net-error",
    "error",
    "sandbox-missing",
    "not-found",
    "budget-exhausted",
    "idle-unknown",
    "resume-failed",
    "starting-stuck",
    "resuming-stuck",
    "not-running",
    "state-error",
    "discovery-incomplete",
    "report-error",
}
TRANSIENT_STATUSES = (408, 429, 500, 502, 503, 504)
# 404/410 send-messagesta tarkoittaa ett\u00e4 conversation on arkistoitu tai
# poistettu. Sandboxia ei ole en\u00e4\u00e4 olemassa, joten nudge ei voi koskaan menn\u00e4
# l\u00e4pi: conversation pit\u00e4\u00e4 korvata uudella.
GONE_STATUSES = (404, 410)


class DiscoveryResult(list):
    """Conversations from discovery, plus whether the fleet listing was complete."""

    def __init__(self, items=(), complete=True):
        super().__init__(items)
        self.complete = complete


# send_nudge palauttaa yhden näistä. Tilapäinen virhe ei ole riski: seuraava
# keepalive-kierros yrittää samaa conversationia uudelleen.
NUDGE_SENT = "sent"
NUDGE_TRANSIENT = "transient"
NUDGE_PERMANENT = "permanent"

# try_resume käyttää samaa nelijakoa. 409 tarkoittaa että sandbox on jo
# käynnistymässä; verkkovirhe tai 5xx on tilapäinen ja seuraava kierros yrittää
# uudelleen. 404/410 tarkoittaa että sandbox on kadonnut.
RESUME_OK = "ok"
RESUME_TRANSIENT = "transient"
RESUME_PERMANENT = "permanent"
RESUME_GONE = "gone"

# wait_for_resumed_sandbox kertoo miksi odotus päättyi. Pelkkä False ei riitä:
# timeout on odotettu välitila, mutta MISSING/ERROR/permanentti virhe ei ole.
WAIT_RUNNING = "running"
WAIT_TIMEOUT = "timeout"
WAIT_MISSING = "missing"
WAIT_ERROR = "error"
WAIT_BUDGET = "budget-exhausted"
WAIT_PERMANENT = "permanent"

# --- Julkisen repon suojaus -------------------------------------------------
# Actions-logit ja step summaryt ovat julkisessa repossa julkisia, joten
# oletuksena repositorion nimi\u00e4, conversation-title\u00e4 eik\u00e4 t\u00e4ytt\u00e4 UUID:t\u00e4
# ei tulosteta. OPENHANDS_VERBOSE=1 palauttaa t\u00e4ydet tiedot paikalliseen ajoon.
VERBOSE = False
_REPO_LABELS: dict = {}


def label_repository(repository: str) -> str:
    """Vakaa, ei-ihmistunnistettava tunniste repositoriolle."""
    if VERBOSE or not repository:
        return repository or "-"
    if repository not in _REPO_LABELS:
        _REPO_LABELS[repository] = f"repo#{len(_REPO_LABELS) + 1}"
    return _REPO_LABELS[repository]


def register_repository_labels(repositories) -> None:
    """Kiinnit\u00e4 tunnisteet deterministisess\u00e4 j\u00e4rjestyksess\u00e4 ennen lokitusta."""
    for repository in sorted(repositories or []):
        label_repository(repository)


def label_conversation(conversation_id: str) -> str:
    if VERBOSE:
        return conversation_id or "-"
    return (conversation_id or "-")[:8]


def outcome_parts(outcome: str):
    """Jaa yhdistetty outcome ("stalled->sandbox-replaced") osiin."""
    return [part for part in str(outcome or "").split("->") if part]


def outcome_matches(outcome: str, candidates) -> bool:
    """Osuuko yksikin outcome-osa annettuun joukkoon?"""
    return any(part in candidates for part in outcome_parts(outcome))


def final_outcome(outcome: str) -> str:
    """Return the final state after any attempted recovery chain."""
    parts = outcome_parts(outcome)
    return parts[-1] if parts else ""


def safe_error_label(exc: Exception) -> str:
    """Describe an error without exposing API bodies, URLs, IDs, or user data."""
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code is not None:
        return f"HTTP {status_code}"
    return type(exc).__name__


def label_title(title) -> str:
    if VERBOSE:
        return repr(title)
    return "'<redacted>'" if title else "''"


# --- Conversation-otsikot ---------------------------------------------------
# Jokainen hallittu conversation nimetään alkamaan repositorion nimellä, jotta
# OpenHands UI:sta näkee yhdellä silmäyksellä mikä repo on työstössä. Tämä on
# tarpeen myös siksi, että API:n kautta luodut conversationit saavat huonot
# automaattiset otsikot (OpenHands issue #13125).
TITLE_SEPARATOR = ": "
DEFAULT_TITLE_SUFFIX = "keepalive"
LEGACY_STOP_TOKENS = ("LOOP-STOP", "DONE")

# Disposable environment/API probes must never become managed agents. Custom
# prefixes can be added with OPENHANDS_SKIP_TITLE_PREFIXES (comma-separated).
DEFAULT_SKIP_TITLE_PREFIXES = (
    "zz env probe",
    "zz environment probe",
    "zz env test",
    "zz probe",
)


def repository_short_name(repository: str) -> str:
    """"org/repo" -> "repo"."""
    return (repository or "").rsplit("/", 1)[-1]


def _clean_title_text(title: str, repository: str) -> str:
    """Pudota emojit, erottimet ja toistuva repo-nimi otsikon alusta."""
    text = (title or "").strip()
    text = re.sub(r"^[^\w]+", "", text, flags=re.UNICODE).strip()
    for candidate in (repository, repository_short_name(repository)):
        if candidate and text.lower().startswith(candidate.lower()):
            text = text[len(candidate):].lstrip(" :-\u2013\u2014").strip()
    return text


def desired_conversation_title(title: str, repository: str):
    """Uusi otsikko, joka alkaa repositorion nimell\u00e4; None jos jo kunnossa.

    Omistaja j\u00e4tet\u00e4\u00e4n pois: "owner/repo" -> "repo", koska se on UI:ssa
    pelkk\u00e4\u00e4 kohinaa. Vanha "owner/repo: ..." -otsikko migroituu t\u00e4ll\u00e4
    kertaalleen muotoon "repo: ...".

    None tarkoittaa ett\u00e4 API-kutsua ei tarvita, joten jokainen ajo ei
    kirjoita conversationin otsikkoa uudelleen.
    """
    repository = (repository or "").strip()
    if not repository:
        return None
    prefix = repository_short_name(repository)
    current = (title or "").strip()
    if current.startswith(prefix + TITLE_SEPARATOR):
        return None
    rest = _clean_title_text(current, repository)
    if not rest:
        rest = DEFAULT_TITLE_SUFFIX
    return f"{prefix}{TITLE_SEPARATOR}{rest}"


def sync_conversation_title(
    base_url, headers, conversation_id, repository, current_title, args
):
    """Pid\u00e4 huoli ett\u00e4 otsikko alkaa repositorion nimell\u00e4.

    Palauttaa True vain jos otsikko oikeasti p\u00e4ivitettiin. Dry-runissa ei
    koskaan kirjoiteta mit\u00e4\u00e4n.
    """
    if not getattr(args, "title_sync", True):
        return False
    desired = desired_conversation_title(current_title, repository)
    if not desired:
        return False
    if args.dry_run:
        print(
            "  DRY-RUN: otsikko alkaisi repositorion nimell\u00e4 "
            f"({label_conversation(conversation_id)})"
        )
        return False
    if budget_exhausted():
        print("  otsikon päivitys: run budget ylitetty -> ei päivitetä")
        return False
    try:
        response = _api_patch(
            f"{base_url}/api/v1/app-conversations/{conversation_id}",
            headers=headers,
            timeout=30,
            json={"title": desired},
        )
        if response.status_code < 300:
            # Otsikko sis\u00e4lt\u00e4\u00e4 repositorion nimen, joten sit\u00e4 ei koskaan
            # tulosteta ilman VERBOSE-tilaa.
            print(
                "  otsikko synkronoitu -> "
                f"{label_conversation(conversation_id)} "
                f"title={label_title(desired)}"
            )
            return True
        print(f"  otsikon päivitys -> HTTP {response.status_code}")
    except Exception as exc:
        print(f"  otsikon päivitys ep\u00e4onnistui: {safe_error_label(exc)}")
    return False


# --- Ajo-budjetti -----------------------------------------------------------
# Vain --once-ajossa (GitHub Actions) k\u00e4yt\u00f6ss\u00e4: pit\u00e4\u00e4 huolen ett\u00e4 ajo
# ehtii kirjoittaa yhteenvedon ennen jobin timeoutia.
_BUDGET_DEADLINE = 0.0
_REPOSITORY_BUDGET_DEADLINE = 0.0


def set_budget_deadline(deadline: float) -> None:
    global _BUDGET_DEADLINE
    _BUDGET_DEADLINE = deadline


def set_repository_deadline(seconds: int) -> None:
    """Start a per-repository deadline for the current --once repository."""
    global _REPOSITORY_BUDGET_DEADLINE
    _REPOSITORY_BUDGET_DEADLINE = (
        time.monotonic() + seconds if seconds > 0 else 0.0
    )


def clear_repository_deadline() -> None:
    global _REPOSITORY_BUDGET_DEADLINE
    _REPOSITORY_BUDGET_DEADLINE = 0.0


def budget_exhausted() -> bool:
    now = time.monotonic()
    return any(
        deadline and now >= deadline
        for deadline in (_BUDGET_DEADLINE, _REPOSITORY_BUDGET_DEADLINE)
    )


def budget_remaining() -> float:
    deadlines = [
        deadline
        for deadline in (_BUDGET_DEADLINE, _REPOSITORY_BUDGET_DEADLINE)
        if deadline
    ]
    if not deadlines:
        return float("inf")
    return max(0.0, min(deadlines) - time.monotonic())


DEFAULT_NUDGE_LOOP = (
    "Jatka autonomista looppia työnkulkusi mukaan.\n\n"
    "1) Tarkista nykyinen tila (git, avoimet työt, roadmap).\n"
    "2) Tarkista tämän repositorion KAIKKI avoimet PR:t jokaisella kierroksella, "
    "ei vain omiasi. Katselmoi diff, keskustelut ja review-kommentit, CI/required "
    "checks, merge-konfliktit sekä PR:n tarkoitus. Arvioi koodi ja testit itse. "
    "Korjaa agentin ratkaistavissa olevat puutteet PR:n omassa haarassa, vastaa "
    "palautteeseen ja pushaa korjaus samaan PR:ään. Älä avaa päällekkäistä PR:ää.\n"
    "3) Mergaa PR heti, kun se on katselmoitu, toteutus ja testit ovat kunnossa, "
    "kaikki vaaditut tarkistukset ovat vihreinä, konflikteja tai ratkaisemattomia "
    "muutosvaatimuksia ei ole ja repositorion suojaussäännöt sallivat mergaamisen. "
    "Käytä repositorion normaalia merge-tapaa (ensisijaisesti squash, jos sallittu), "
    "älä koskaan ohita vaadittuja checkejä, hyväksyntöjä tai branch protectionia. "
    "Jos checkit ovat vielä käynnissä, jatka muuta työtä ja tarkista PR uudelleen "
    "seuraavalla kierroksella. Mergetyn PR:n haara voidaan poistaa turvallisesti.\n"
    "4) Jätä PR odottamaan ihmistä VAIN, jos siinä on selkeä ihmisblokkeri: esimerkiksi "
    "label tai PR:n/kommentin eksplisiittinen ohje kuten human-only, needs-human, "
    "do-not-merge tai päätös, joka vaatii ihmisen tuote-, tietoturva-, liiketoiminta- "
    "tai manuaalisen hyväksynnän. Myös pakollinen ihmishyväksyntä tai ratkaisematon "
    "ihmisen muutospyyntö estää mergaamisen. Dokumentoi täsmällinen blokkeri. "
    "Älä tulkitse tavallista tarkistuspyyntöä automaattisesti ihmisblokkeriksi: "
    "korjaa itse ratkaistavat asiat ja jatka. Tutkimus-/suositus-PR, joka on "
    "tarkoituksella jätetty ihmisarvioon, kuuluu tähän poikkeukseen.\n"
    "5) Jatka kesken olevaa varsinaista työtä ilman turhaa selittelyä. Ennen uuden "
    "työn aloittamista tarkista issue-työ ja varmista, ettei toinen agentti tee samaa. "
    "Vältä duplikaatit.\n"
    "6) Jos nykyiset tehtävät loppuvat: ota lisää töitä roadmapilta tai avoimista "
    "issueista (kun säännöt sen sallivat).\n"
    "7) Jos roadmap ja issuet ovat tyhjät: aloita itse uusi feature tai merkittävä "
    "parannus, joka vie sovellusta eteenpäin. Valitse käyttäjälle arvokkain ja "
    "perustele lyhyesti miksi.\n"
    "8) Vasta jos sovellus on mielestäsi käytännössä valmis eikä järkevää uutta "
    "tekemistä ole: valitse tärkeä, vielä käsittelemätön aihe, tutki se huolellisesti "
    "ja kirjaa tulokset sekä suositukset uuteen PR:ään. Merkitse se selvästi "
    "ihmisarvioon jätettäväksi äläkä mergaa sitä.\n"
    "9) Pushaa muutokset PR:n omaan haaraan. Älä koskaan tee suoria committeja "
    "main-haaraan tai kierrä repositorion suojaussääntöjä.\n\n"
    "Looppi ei pysähdy. Älä vastaa pelkällä lopetusmerkillä: jos nykyinen työ "
    "loppuu, jatka avoimien PR:ien katselmoinnista ja siirry sitten seuraavaan "
    "arvokkaaseen tehtävään."
)

DEFAULT_NUDGE_STALLED = (
    "Et ole vastannut edellisiin nudgeihin. Jatka nyt ilman uutta selityst\u00e4.\n\n"
    "Tarkista git-tila ja avoimet PR:t, tee seuraava konkreettinen askel ja pushaa "
    "muutos PR:n omaan haaraan. \u00c4l\u00e4 vastaa pelk\u00e4ll\u00e4 lopetusmerkill\u00e4."
)


DEFAULT_NUDGE_TASK = (
    "Jatka teht\u00e4v\u00e4\u00e4 siit\u00e4 mihin j\u00e4it.\n\n"
    "Tarkista ensin nykyinen tila ja jatka itse teht\u00e4v\u00e4n suorittamista "
    "ilman turhaa selittely\u00e4.\n\n"
    "Jos teht\u00e4v\u00e4 on t\u00e4ysin valmis, vastaa t\u00e4sm\u00e4lleen:\n"
    "DONE\n\n"
    "Jos teht\u00e4v\u00e4 ei ole viel\u00e4 valmis, jatka ty\u00f6skentely\u00e4 ja vie teht\u00e4v\u00e4 "
    "mahdollisimman pitk\u00e4lle."
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "")
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"{name} pitää olla kokonaisluku, sai {raw!r}", file=sys.stderr)
        sys.exit(2)


def parse_args():
    parser = argparse.ArgumentParser(description="OpenHands conversation keepalive")
    parser.add_argument("--conversation-id", action="append", default=None)
    parser.add_argument("--base-url", default=os.getenv("OPENHANDS_BASE_URL", "https://app.all-hands.dev"))
    mode = os.getenv("OPENHANDS_NUDGE_MODE", "loop").lower()
    if mode not in ("loop", "task"):
        mode = "loop"
    parser.add_argument("--nudge-mode", choices=("loop", "task"), default=mode)
    parser.add_argument("--nudge", default=None)
    parser.add_argument(
        "--stalled-nudge",
        default=os.getenv("OPENHANDS_STALLED_NUDGE", "").strip() or None,
        help="Nudge, kun agentti ei ole vastannut kahteen edelliseen nudgeen",
    )
    parser.add_argument("--interval", type=int, default=_env_int("OPENHANDS_POLL_INTERVAL", 120))
    parser.add_argument("--idle-timeout", type=int, default=_env_int("OPENHANDS_IDLE_TIMEOUT", 900))
    parser.add_argument("--resume-cooldown", type=int, default=_env_int("OPENHANDS_RESUME_COOLDOWN", 900))
    parser.add_argument(
        "--min-nudge-interval",
        type=int,
        default=_env_int("OPENHANDS_MIN_NUDGE_INTERVAL", 900),
        help="Nudgea ei lähetetä samalle conversationille tätä tiheämmin (s)",
    )
    parser.add_argument(
        "--max-stalled-nudges",
        type=int,
        default=_env_int("OPENHANDS_MAX_STALLED_NUDGES", 4),
        help="Kuinka monen vastaamattoman nuden jälkeen conversation korvataan",
    )
    parser.add_argument(
        "--run-budget",
        type=int,
        default=_env_int("OPENHANDS_RUN_BUDGET_SECONDS", 780),
        help="--once-ajon aikabudjetti sekunteina (0 = ei rajaa)",
    )
    parser.add_argument(
        "--repository-budget",
        type=int,
        default=_env_int("OPENHANDS_REPOSITORY_BUDGET_SECONDS", 0),
        help="Yhden repositorion aikabudjetti --once-ajossa (0 = ei rajaa)",
    )
    parser.add_argument("--resume-wait-seconds", type=int, default=_env_int("OPENHANDS_RESUME_WAIT_SECONDS", 90))
    parser.add_argument("--resume-poll-interval", type=int, default=_env_int("OPENHANDS_RESUME_POLL_INTERVAL", 5))
    parser.add_argument(
        "--retry-alert-after",
        type=int,
        default=_env_int("OPENHANDS_RETRY_ALERT_AFTER", 4),
        help="Kuinka monen peräkkäisen transientin retryn jälkeen tila on riski",
    )
    parser.add_argument(
        "--state-file",
        default=os.getenv("OPENHANDS_STATE_FILE", ""),
        help="Polku, johon peräkkäiset retryt tallennetaan ajokertojen välillä",
    )
    parser.add_argument(
        "--report-json",
        default=os.getenv("OPENHANDS_REPORT_JSON", ""),
        help="Kirjoita koneellisesti luettava yhteenveto annettuun tiedostoon",
    )
    parser.add_argument(
        "--fail-on-attention",
        action="store_true",
        default=_env_bool("OPENHANDS_FAIL_ON_ATTENTION"),
        help="Palauta virhe jos jokin conversation vaatii ihmisen",
    )
    parser.add_argument(
        "--fail-on-risk",
        action="store_true",
        default=_env_bool("OPENHANDS_FAIL_ON_RISK"),
        help="Fail the run if any repository remains in an unresolved risk state",
    )
    parser.add_argument(
        "--title-sync",
        action=argparse.BooleanOptionalAction,
        default=_env_bool("OPENHANDS_TITLE_SYNC", True),
        help="Pidä conversation-otsikot repositorion nimellä alkavina",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        default=_env_bool("OPENHANDS_VERBOSE"),
        help="Näytä repositoriot, titlet ja täydet ID:t (vain paikalliseen ajoon)",
    )
    parser.add_argument("--dry-run", action="store_true", default=_env_bool("OPENHANDS_DRY_RUN"))
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Print the effective configuration and exit without calling the API",
    )
    parser.add_argument("--discover", action="store_true", default=_env_bool("OPENHANDS_AUTO_DISCOVER"))
    parser.add_argument("--discover-limit", type=int, default=_env_int("OPENHANDS_DISCOVER_LIMIT", 50))
    parser.add_argument("--discover-max-pages", type=int, default=_env_int("OPENHANDS_DISCOVER_MAX_PAGES", 100))
    parser.add_argument("--no-done-check", action="store_true", default=_env_bool("OPENHANDS_NO_DONE_CHECK"))
    args = parser.parse_args()
    if args.nudge is None:
        args.nudge = DEFAULT_NUDGE_LOOP if args.nudge_mode == "loop" else DEFAULT_NUDGE_TASK
    env_nudge = os.getenv("OPENHANDS_NUDGE", "").strip()
    if env_nudge:
        args.nudge = env_nudge
    return args


def resolve_conversation_ids(args):
    ids = []
    if args.conversation_id:
        ids.extend(args.conversation_id)
    for raw in os.getenv("OPENHANDS_CONVERSATION_IDS", "").split(","):
        if raw.strip():
            ids.append(raw.strip())
    singular = os.getenv("OPENHANDS_CONVERSATION_ID", "").strip()
    if singular:
        ids.append(singular)
    seen, unique = set(), []
    for value in ids:
        key = conversation_id_key(value)
        if key and key not in seen:
            seen.add(key)
            unique.append(value.strip())
    return unique


def conversation_id_key(value):
    """Normalize a conversation ID for case-insensitive comparison."""
    return (value or "").strip().casefold()


def resolve_skip_ids():
    return {
        conversation_id_key(value)
        for value in os.getenv("OPENHANDS_SKIP_IDS", "").split(",")
        if value.strip()
    }


def is_skipped_conversation_id(conversation_id, skip_ids):
    """Compare IDs case-insensitively; UUIDs are not case-sensitive."""
    return conversation_id_key(conversation_id) in {
        conversation_id_key(value) for value in (skip_ids or set())
    }


def normalize_repository_name(repository: str) -> str:
    """Normalize owner/repo names for case-insensitive skip-list matching."""
    return repository.strip().rstrip("/").casefold() if isinstance(repository, str) else ""


def resolve_skip_repositories():
    """Read the optional comma-separated repository denylist from the environment."""
    return {
        normalized
        for raw in os.getenv("OPENHANDS_SKIP_REPOSITORIES", "").split(",")
        if (normalized := normalize_repository_name(raw))
    }


def repository_matches_entries(repository, entries):
    """Match an exact owner/repo entry or an owner-wide ``owner/*`` entry."""
    repository = normalize_repository_name(repository)
    entries = {
        normalize_repository_name(entry) for entry in (entries or ())
    }
    if repository in entries:
        return True
    owner = repository.split("/", 1)[0]
    return f"{owner}/*" in entries


def is_repository_skipped(repository, skip_repositories):
    return repository_matches_entries(repository, skip_repositories)


def resolve_only_repositories():
    """Read the optional repository allowlist from the environment."""
    return {
        normalized
        for raw in os.getenv("OPENHANDS_ONLY_REPOSITORIES", "").split(",")
        if (normalized := normalize_repository_name(raw))
    }


def _invalid_repository_entries(raw):
    invalid = []
    for entry in (raw or "").split(","):
        value = entry.strip().rstrip("/")
        if not value:
            continue
        parts = value.split("/")
        if (
            len(parts) != 2
            or not parts[0].strip()
            or not parts[1].strip()
            or parts[0] != parts[0].strip()
            or parts[1] != parts[1].strip()
            or ("*" in value and (parts[0] == "*" or parts[1] != "*"))
        ):
            invalid.append(entry.strip())
    return invalid


def invalid_skip_repository_entries(raw=None):
    """Return skip-list entries that are not shaped like owner/repo.

    The values are returned only for tests and diagnostics; callers must not
    print them because repository names are redacted from public logs.
    """
    raw = os.getenv("OPENHANDS_SKIP_REPOSITORIES", "") if raw is None else raw
    return _invalid_repository_entries(raw)


def invalid_only_repository_entries(raw=None):
    raw = os.getenv("OPENHANDS_ONLY_REPOSITORIES", "") if raw is None else raw
    return _invalid_repository_entries(raw)


def resolve_skip_title_prefixes():
    """Return built-in probe prefixes plus optional configured title prefixes."""
    values = list(DEFAULT_SKIP_TITLE_PREFIXES)
    values.extend(os.getenv("OPENHANDS_SKIP_TITLE_PREFIXES", "").split(","))
    result = []
    seen = set()
    for value in values:
        prefix = re.sub(
            r"^[^\w]+", "", (value or "").strip(), flags=re.UNICODE
        ).casefold()
        if prefix and prefix not in seen:
            seen.add(prefix)
            result.append(prefix)
    return tuple(result)


def is_ignored_probe_conversation(item, prefixes=None):
    """Identify named disposable environment probes without matching ordinary work."""
    if not isinstance(item, dict):
        return False
    title = item.get("title")
    if not isinstance(title, str):
        return False
    normalized_title = re.sub(
        r"^[^\w]+", "", title.strip(), flags=re.UNICODE
    ).casefold()
    if prefixes is None:
        prefixes = resolve_skip_title_prefixes()
    for prefix in prefixes:
        prefix = (prefix or "").strip().casefold()
        if not prefix or not normalized_title.startswith(prefix):
            continue
        remainder = normalized_title[len(prefix):]
        if not remainder or remainder[0].isspace() or remainder[0] in ":-—(":
            return True
    return False


def retry_state_key(conversation_id):
    """Hash conversation IDs so the shared cache never contains raw UUIDs."""
    return hashlib.sha256(
        conversation_id_key(conversation_id).encode("utf-8")
    ).hexdigest()


def load_state(path):
    """Load retry streaks and resume cooldown timestamps from the previous run."""
    if not path:
        return {}, {}
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}, {}
    except Exception as exc:
        raise StateFileError(safe_error_label(exc)) from exc
    if not isinstance(payload, dict):
        raise StateFileError("state payload is not an object")
    if payload.get("version") not in (1, 2):
        raise StateFileError("unsupported state version")
    raw_streaks = payload.get("retry_streaks")
    streaks = {}
    if isinstance(raw_streaks, dict):
        for conversation_id, record in raw_streaks.items():
            if not isinstance(conversation_id, str) or not isinstance(record, dict):
                continue
            outcome = record.get("outcome")
            try:
                count = int(record.get("count", 0))
            except (TypeError, ValueError, OverflowError):
                continue
            if outcome in RETRY_OUTCOMES and count > 0:
                streaks[conversation_id] = {"outcome": outcome, "count": count}

    resume_times = {}
    raw_resume = payload.get("last_resume")
    if payload.get("version") == 2 and isinstance(raw_resume, dict):
        for conversation_id, timestamp in raw_resume.items():
            if not isinstance(conversation_id, str) or isinstance(timestamp, bool):
                continue
            try:
                timestamp = float(timestamp)
            except (TypeError, ValueError):
                continue
            if math.isfinite(timestamp) and timestamp > 0:
                resume_times[conversation_id] = timestamp
    return streaks, resume_times


def save_state(path, streaks, resume_times):
    """Persist retry streaks and resume times atomically.

    Returns an empty string on success, or a safe error label when the
    state cannot be written.
    """
    if not path:
        return ""
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        temporary = path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "version": 2,
                    "retry_streaks": streaks,
                    "last_resume": resume_times,
                },
                handle,
                sort_keys=True,
            )
        os.replace(temporary, path)
    except Exception as exc:
        label = safe_error_label(exc)
        print(f"  tilan tallennus epäonnistui: {label}")
        return label
    return ""


def update_retry_streak(streaks, conversation_id, outcome):
    """Count consecutive retries; clear on any other outcome.

    A cooldown ``paused`` between resume attempts is part of the same
    stuck-resume streak. Without this exception a run interval shorter than
    the resume cooldown would reset the count on every other pass, so a
    permanently stuck resume would never escalate.
    """
    if not conversation_id:
        return
    key = final_outcome(outcome)
    state_key = retry_state_key(conversation_id)
    if key not in RETRY_OUTCOMES:
        if key == "budget-exhausted":
            return
        previous = streaks.get(state_key) or {}
        if key == "paused" and previous.get("outcome") in (
            "resuming",
            "resume-retry",
        ):
            return
        streaks.pop(state_key, None)
        return
    previous = streaks.get(state_key) or {}
    count = int(previous.get("count", 0)) + 1 if previous.get("outcome") == key else 1
    streaks[state_key] = {"outcome": key, "count": count}


def escalate_stuck_retries(results, streaks, threshold):
    """Turn a retry that has repeated across runs into an at-risk outcome."""
    escalated = []
    for repository, conversation_id, outcome in results:
        key = final_outcome(outcome)
        record = streaks.get(retry_state_key(conversation_id)) or {}
        if (
            key in RETRY_OUTCOMES
            and record.get("outcome") == key
            and int(record.get("count", 0)) >= threshold
        ):
            outcome = f"{outcome}-stuck"
        escalated.append((repository, conversation_id, outcome))
    return escalated


def _checked_state_keys(results, complete):
    """Return hashed keys that were actually checked, or None to keep all.

    A budget-exhausted row means the repository was skipped, not removed.
    An incomplete discovery listing has the same problem: repositories
    missing from the listing were not checked.
    """
    if not complete or not results:
        return None
    if any(final_outcome(outcome) == "budget-exhausted" for _, _, outcome in results):
        return None
    return {
        retry_state_key(conversation_id)
        for _, conversation_id, _ in results
        if conversation_id
    }


def prune_retry_streaks(streaks, results, complete=True):
    """Drop streaks for conversations that are no longer checked."""
    current = _checked_state_keys(results, complete)
    if current is None:
        return
    for state_key in list(streaks):
        if state_key not in current:
            del streaks[state_key]


def prune_resume_times(resume_times, results, complete=True, keep=None):
    """Drop resume timestamps for conversations that are no longer checked."""
    current = _checked_state_keys(results, complete)
    if current is None:
        return
    current.update(keep or ())
    for state_key in list(resume_times):
        if state_key not in current:
            del resume_times[state_key]


def parse_updated_at(value: str) -> float:
    if not value:
        return 0.0
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


GET_RETRY_ATTEMPTS = 3
GET_RETRY_DELAY = 1.0
START_RETRY_ATTEMPTS = 3
START_RETRY_DELAY = 2.0


def _get_retry_delay(headers=None):
    return min(parse_retry_after(headers, default=GET_RETRY_DELAY), 30.0)


def get_conversation(base_url, headers, conversation_id):
    last_error = None
    for attempt in range(1, GET_RETRY_ATTEMPTS + 1):
        try:
            response = _api_get(
                f"{base_url}/api/v1/app-conversations",
                headers=headers,
                params={"ids": conversation_id},
                timeout=30,
            )
            status = getattr(response, "status_code", 200)
            if status in GONE_STATUSES:
                raise ConversationNotFound(conversation_id)
            if status in TRANSIENT_STATUSES and attempt < GET_RETRY_ATTEMPTS:
                delay = _get_retry_delay(getattr(response, "headers", None))
                if budget_exhausted() or delay > budget_remaining():
                    response.raise_for_status()
                print(
                    f"  conversation {label_conversation(conversation_id)}: "
                    f"tilap\u00e4inen HTTP {status} -> uusi yritys {delay:.1f}s kuluttua"
                )
                time.sleep(delay)
                continue
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict):
                if isinstance(payload.get("items"), list):
                    items = payload["items"]
                elif isinstance(payload.get("results"), list):
                    items = payload["results"]
                elif payload.get("id"):
                    return payload
                else:
                    items = []
            elif isinstance(payload, list):
                items = payload
            else:
                items = []
            if not items or not isinstance(items[0], dict):
                raise ConversationNotFound(conversation_id)
            return items[0]
        except ConversationNotFound:
            raise
        except RequestsHTTPError as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in GONE_STATUSES:
                raise ConversationNotFound(conversation_id)
            if status in TRANSIENT_STATUSES and attempt < GET_RETRY_ATTEMPTS:
                delay = _get_retry_delay(
                    getattr(getattr(exc, "response", None), "headers", None)
                )
                if budget_exhausted() or delay > budget_remaining():
                    raise
                print(
                    f"  conversation {label_conversation(conversation_id)}: "
                    f"tilap\u00e4inen HTTP {status} -> uusi yritys {delay:.1f}s kuluttua"
                )
                time.sleep(delay)
                continue
            raise
        except RequestsRequestException as exc:
            last_error = exc
            if attempt >= GET_RETRY_ATTEMPTS:
                raise
            if budget_exhausted() or GET_RETRY_DELAY > budget_remaining():
                raise
            print(
                f"  conversation {label_conversation(conversation_id)}: "
                f"verkkovirhe ({safe_error_label(exc)}) -> uusi yritys "
                f"{GET_RETRY_DELAY:.1f}s kuluttua"
            )
            time.sleep(GET_RETRY_DELAY)
    if last_error is not None:
        raise last_error
    raise RuntimeError("conversation retry exhausted")


def conversation_created_ts(conversation: dict) -> float:
    """Use creation time for canonical ordering, with updated_at as a fallback."""
    return parse_updated_at(conversation.get("created_at", "")) or parse_updated_at(
        conversation.get("updated_at", "")
    )


DISCOVERY_RETRY_ATTEMPTS = 3
DISCOVERY_RETRY_DELAY = 2.0


def _discovery_retry_delay(headers=None):
    return min(parse_retry_after(headers, default=DISCOVERY_RETRY_DELAY), 30.0)


def _fetch_discovery_page(base_url, headers, params, page):
    """Fetch one discovery page, retrying transient failures within the run budget."""
    last_error = None
    for attempt in range(1, DISCOVERY_RETRY_ATTEMPTS + 1):
        try:
            response = _api_get(
                f"{base_url}/api/v1/app-conversations/search",
                headers=headers,
                params=params,
                timeout=45,
            )
            status = getattr(response, "status_code", 200)
            if status in TRANSIENT_STATUSES and attempt < DISCOVERY_RETRY_ATTEMPTS:
                delay = _discovery_retry_delay(getattr(response, "headers", None))
                if budget_exhausted() or delay > budget_remaining():
                    return None, RuntimeError("run budget exhausted before retry")
                print(
                    f"  discover: sivu {page} tilap\u00e4inen HTTP {status} -> "
                    f"uusi yritys {delay:.1f}s kuluttua"
                )
                time.sleep(delay)
                continue
            response.raise_for_status()
            return response.json(), None
        except RequestsHTTPError as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in TRANSIENT_STATUSES and attempt < DISCOVERY_RETRY_ATTEMPTS:
                delay = _discovery_retry_delay(
                    getattr(getattr(exc, "response", None), "headers", None)
                )
                if budget_exhausted() or delay > budget_remaining():
                    return None, exc
                print(
                    f"  discover: sivu {page} tilap\u00e4inen HTTP {status} -> "
                    f"uusi yritys {delay:.1f}s kuluttua"
                )
                time.sleep(delay)
                continue
            return None, exc
        except RequestsRequestException as exc:
            last_error = exc
            if attempt >= DISCOVERY_RETRY_ATTEMPTS:
                return None, exc
            if budget_exhausted() or DISCOVERY_RETRY_DELAY > budget_remaining():
                return None, exc
            print(
                f"  discover: sivu {page} verkkovirhe ({safe_error_label(exc)}) -> "
                f"uusi yritys {DISCOVERY_RETRY_DELAY:.1f}s kuluttua"
            )
            time.sleep(DISCOVERY_RETRY_DELAY)
        except Exception as exc:
            return None, exc
    return None, last_error or RuntimeError("discovery retry exhausted")


def discover_conversations(base_url, headers, limit=50, max_pages=100):
    """Return all available conversations, paginating through the V1 search API.

    ``complete`` is false when pagination stopped early, because a partial
    listing must not be treated as the whole fleet when pruning state.
    """
    all_items = []
    seen = set()
    seen_page_ids = set()
    complete = True
    page_id = None
    for page in range(1, max_pages + 1):
        if budget_exhausted():
            print("  discover: run budget ylitetty -> k\u00e4ytet\u00e4\u00e4n l\u00f6ydetyt")
            complete = False
            break
        params = {"limit": limit}
        if page_id:
            params["page_id"] = page_id
        payload, error = _fetch_discovery_page(base_url, headers, params, page)
        if error is not None:
            # Osittainen tulos on paljon parempi kuin tyhj\u00e4: yksi hidas tai
            # ep\u00e4onnistunut sivu ei saa pudottaa koko fleeti\u00e4.
            print(
                f"  discover: sivu {page} ep\u00e4onnistui ({safe_error_label(error)}) -> jatketaan "
                f"{len(all_items)} l\u00f6ydetyll\u00e4 conversationilla"
            )
            complete = False
            break

        if page_id:
            seen_page_ids.add(page_id)
        if isinstance(payload, dict):
            items = payload.get("items") or payload.get("results") or []
            next_page_id = payload.get("next_page_id")
        elif isinstance(payload, list):
            items = payload
            next_page_id = None
        else:
            items = []
            next_page_id = None

        for item in items:
            if not isinstance(item, dict):
                continue
            cid = (item.get("id") or "").strip()
            key = conversation_id_key(cid)
            if key and key not in seen:
                seen.add(key)
                all_items.append(item)

        if not next_page_id:
            break
        if next_page_id == page_id or next_page_id in seen_page_ids:
            complete = False
            break
        page_id = next_page_id
    else:
        print(f"  discover: max pages {max_pages} reached")
        complete = False

    print(f"  discover: {len(all_items)} conversations")
    return DiscoveryResult(all_items, complete=complete)


def _repository_from_conversation(conversation):
    if not isinstance(conversation, dict):
        return ""
    repository = conversation.get("selected_repository")
    return repository.strip() if isinstance(repository, str) else ""


def group_conversations_by_repository(
    items, skip_ids=None, skip_repositories=None, excluded_repositories=None,
    skip_title_prefixes=None, excluded_probe_ids=None, only_repositories=None,
):
    groups = {}
    skip_ids = skip_ids or set()
    excluded_repositories = (
        excluded_repositories if excluded_repositories is not None else set()
    )
    skip_repositories = {
        normalized
        for repository in (skip_repositories or set())
        if (normalized := normalize_repository_name(repository))
    }
    only_repositories = {
        normalized
        for repository in (only_repositories or set())
        if (normalized := normalize_repository_name(repository))
    }
    for item in items:
        if not isinstance(item, dict):
            continue
        cid = (item.get("id") or "").strip()
        repository = _repository_from_conversation(item)
        normalized_repository = normalize_repository_name(repository)
        if not cid or not repository:
            continue
        if is_ignored_probe_conversation(item, skip_title_prefixes):
            if excluded_probe_ids is not None:
                excluded_probe_ids.add(cid)
            print("  probe/test conversation excluded by title prefix")
            continue
        if is_repository_skipped(normalized_repository, skip_repositories):
            excluded_repositories.add(normalized_repository)
            continue
        if only_repositories and not repository_matches_entries(
            normalized_repository, only_repositories
        ):
            excluded_repositories.add(normalized_repository)
            continue
        if is_skipped_conversation_id(cid, skip_ids):
            continue
        groups.setdefault(normalized_repository, []).append(item)

    for repository, candidates in groups.items():
        candidates.sort(
            key=lambda item: (conversation_created_ts(item), str(item.get("id") or "")),
            reverse=True,
        )
        groups[repository] = candidates
    return groups


def select_latest_per_repository(groups):
    """Choose the newest usable conversation, falling back to recoverable errors.

    A newer ERROR sandbox must not mask an older RUNNING/PAUSED/STARTING one.
    If no usable candidate exists, retain the newest non-missing candidate so
    the regular recovery path can attempt repair or replace it.
    """
    selected = {}
    for repository, candidates in groups.items():
        if not candidates:
            continue
        # Prefer the newest operational conversation over a newer ERROR session.
        usable = [
            c for c in candidates
            if c.get("sandbox_status") in ("RUNNING", "PAUSED", "STARTING")
        ]
        present = [c for c in candidates if c.get("sandbox_status") != "MISSING"]
        selected[repository] = (usable or present or candidates)[0]
    return selected


def order_candidates(canonical, candidates):
    """Canonical ensin, muut alkuper\u00e4isess\u00e4 (uusin ensin) j\u00e4rjestyksess\u00e4.

    recover_repository_after_loss() olettaa ett\u00e4 candidates[0] on se
    conversation, joka juuri menetettiin, ja kokeilee sen j\u00e4lkeen muita.
    """
    canonical_id = (canonical.get("id") or "").strip()
    ordered = [canonical]
    for candidate in candidates:
        if (candidate.get("id") or "").strip() != canonical_id:
            ordered.append(candidate)
    return ordered


def nudge_threshold(args) -> int:
    """Nudge vasta kun idle ylitt\u00e4\u00e4 sek\u00e4 idle-timeoutin ett\u00e4 min-v\u00e4lin."""
    return max(args.idle_timeout, args.min_nudge_interval)


def select_nudge_text(args, events):
    """Use a shorter, more direct nudge after two unanswered user messages."""
    if getattr(args, "nudge_mode", "loop") != "loop" or events is None:
        return args.nudge
    if count_trailing_user_messages(events) < 2:
        return args.nudge
    return getattr(args, "stalled_nudge", None) or DEFAULT_NUDGE_STALLED


def _coerce_text(value):
    try:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "".join(_coerce_text(i) for i in value if _coerce_text(i))
        if isinstance(value, dict):
            if isinstance(value.get("text"), str):
                return value["text"]
            if "content" in value:
                return _coerce_text(value["content"])
        return ""
    except Exception:
        return ""


def _event_text(event):
    try:
        if not isinstance(event, dict):
            return ""
        for key in ("llm_message", "message", "content", "text"):
            t = _coerce_text(event.get(key))
            if t:
                return t
        return ""
    except Exception:
        return ""


def _event_timestamp(event):
    try:
        return parse_updated_at(event.get("timestamp", "")) if isinstance(event, dict) else 0.0
    except Exception:
        return 0.0


def sorted_messages(events):
    """Viestit uusin ensin: timestampilla jos saatavilla, muuten lista käännettynä."""
    messages = [
        e for e in (events or [])
        if isinstance(e, dict)
        and e.get("source") in ("agent", "user")
        and _event_text(e).strip()
    ]
    if not messages:
        return []
    if any(_event_timestamp(e) > 0 for e in messages):
        messages.sort(key=_event_timestamp, reverse=True)
    else:
        messages = messages[::-1]
    return messages


def latest_agent_is_stop_token(events) -> bool:
    """Onko uusin agentin viesti lopetusmerkki (LOOP-STOP / DONE)?

    Loop-moodissa lopetusmerkki ei enää pysäytä valvontaa. Tämä on vain
    näkyvyyttä varten: lokiin jää merkintä siitä että agentti ilmoitti
    lopettavansa, jolloin se ohjataan aloittamaan uusi feature.
    """
    try:
        messages = sorted_messages(events)
        if not messages or messages[0].get("source") != "agent":
            return False
        return _event_text(messages[0]).strip().upper() in LEGACY_STOP_TOKENS
    except Exception:
        return False


def is_stop_message(events, nudge_mode: str) -> bool:
    """Onko conversation tarkoituksella lopetettu?

    Vain task-moodissa on lopetustoken (t\u00e4sm\u00e4lleen "DONE"). Loop-moodissa
    lopetustokenia ei ole lainkaan: ty\u00f6n loppuessa agentti siirtyy
    tutkimusty\u00f6h\u00f6n, joten mik\u00e4\u00e4n viesti ei pys\u00e4yt\u00e4 valvontaa. N\u00e4in agentin
    vahingossa l\u00e4hett\u00e4m\u00e4 lopetusmerkki ei tapa conversationia pysyv\u00e4sti.
    """
    if nudge_mode != "task":
        return False
    try:
        messages = sorted_messages(events)
        if not messages:
            return False
        latest = messages[0]
        if latest.get("source") != "agent":
            return False
        return _event_text(latest).strip().upper() == "DONE"
    except Exception:
        return False


def count_trailing_user_messages(events) -> int:
    """Montako vastaamatonta k\u00e4ytt\u00e4j\u00e4n viesti\u00e4 conversationin lopussa on?

    Jokainen nudge on k\u00e4ytt\u00e4j\u00e4n viesti. Jos agentti ei vastaa niihin,
    m\u00e4\u00e4r\u00e4 kasvaa. N\u00e4in n\u00e4hd\u00e4\u00e4n ilman jaettua tilaa ett\u00e4 conversation on
    jumissa (agentti ei reagoi nudgeihin) ja se on aika korvata.
    """
    try:
        messages = sorted_messages(events)
        if not messages:
            return 0
        count = 0
        for event in messages:
            if event.get("source") == "user":
                count += 1
            else:
                break
        return count
    except Exception:
        return 0


def _events_from_payload(payload):
    if isinstance(payload, dict):
        for key in ("items", "results", "events"):
            if isinstance(payload.get(key), list):
                return payload[key]
        return []
    return payload if isinstance(payload, list) else []


def fetch_recent_events(base_url, headers, conversation_id, limit=20):
    if budget_exhausted():
        print("  event-haku: run budget ylitetty -> ei haeta")
        return None
    last_error = None
    for attempt in range(1, GET_RETRY_ATTEMPTS + 1):
        try:
            r = _api_get(
                f"{base_url}/api/v1/conversation/{conversation_id}/events/search",
                headers=headers,
                params={"limit": limit, "sort_order": "TIMESTAMP_DESC"},
                timeout=30,
            )
            status = getattr(r, "status_code", 200)
            if status in TRANSIENT_STATUSES and attempt < GET_RETRY_ATTEMPTS:
                delay = _get_retry_delay(getattr(r, "headers", None))
                if budget_exhausted() or delay > budget_remaining():
                    r.raise_for_status()
                print(
                    f"  event-haku: tilap\u00e4inen HTTP {status} -> "
                    f"uusi yritys {delay:.1f}s kuluttua"
                )
                time.sleep(delay)
                continue
            r.raise_for_status()
            return _events_from_payload(r.json())
        except RequestsHTTPError as exc:
            last_error = exc
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in TRANSIENT_STATUSES and attempt < GET_RETRY_ATTEMPTS:
                delay = _get_retry_delay(
                    getattr(getattr(exc, "response", None), "headers", None)
                )
                if budget_exhausted() or delay > budget_remaining():
                    break
                print(
                    f"  event-haku: tilap\u00e4inen HTTP {status} -> "
                    f"uusi yritys {delay:.1f}s kuluttua"
                )
                time.sleep(delay)
                continue
            break
        except RequestsRequestException as exc:
            last_error = exc
            if attempt >= GET_RETRY_ATTEMPTS:
                break
            if budget_exhausted() or GET_RETRY_DELAY > budget_remaining():
                break
            print(
                f"  event-haku: verkkovirhe ({safe_error_label(exc)}) -> "
                f"uusi yritys {GET_RETRY_DELAY:.1f}s kuluttua"
            )
            time.sleep(GET_RETRY_DELAY)
        except Exception as exc:
            last_error = exc
            break
    print(f"  event-haku ep\u00e4onnistui: {safe_error_label(last_error)}")
    return None


def latest_activity_ts(base_url, headers, conversation_id, updated_ts: float):
    events = fetch_recent_events(base_url, headers, conversation_id, limit=20)
    if events is None:
        return updated_ts
    # updated_at can change when a sandbox resumes even if the conversation
    # has not had new activity. Prefer timestamped history when available so
    # that resuming does not restart the idle clock on the next keepalive run.
    best = 0.0
    for event in events:
        ts = _event_timestamp(event)
        if ts > best:
            best = ts
    return best or updated_ts


def try_resume(base_url, headers, sandbox_id, dry_run):
    """Resume a paused sandbox.

    Returns RESUME_OK, RESUME_TRANSIENT, RESUME_PERMANENT, or RESUME_GONE.
    A transient failure is retried by the next keepalive pass; it is not a lost
    sandbox. RESUME_GONE means the sandbox no longer exists and recovery must
    replace the conversation.
    """
    if not sandbox_id:
        print("  resume: sandbox_id puuttuu")
        return RESUME_PERMANENT
    if dry_run:
        print("  DRY-RUN: resumea ei lähetetty")
        return RESUME_OK
    if budget_exhausted():
        print("  resume: run budget ylitetty -> resumea ei lähetetä")
        return RESUME_TRANSIENT
    try:
        r = _api_post(f"{base_url}/api/v1/sandboxes/{sandbox_id}/resume", headers=headers, timeout=30)
        print(f"  resume -> HTTP {r.status_code}")
        if r.status_code < 300:
            return RESUME_OK
        if r.status_code in GONE_STATUSES:
            return RESUME_GONE
        if r.status_code == 409 or r.status_code in TRANSIENT_STATUSES:
            return RESUME_TRANSIENT
        return RESUME_PERMANENT
    except Exception as exc:
        print(f"  resume epäonnistui: {safe_error_label(exc)}")
        return RESUME_TRANSIENT



def wait_for_resumed_sandbox(base_url, headers, conversation_id, sandbox_id, timeout=90, interval=5):
    """Wait for a resumed sandbox and return why the wait ended.

    Resuming is asynchronous: the sandbox reports STARTING first and OpenHands
    rejects send-message with HTTP 409 until it is RUNNING. A plain timeout is
    an expected in-progress state; MISSING, ERROR, or a permanent API error is
    not, and the caller must classify it as a failure.
    """
    timeout = max(0, int(timeout))
    interval = max(1, int(interval))
    deadline = time.time() + timeout
    attempt = 0
    while True:
        if budget_exhausted():
            print("  resume wait: run budget ylitetty")
            return WAIT_BUDGET
        attempt += 1
        try:
            conversation = get_conversation(base_url, headers, conversation_id)
        except ConversationNotFound:
            print(
                "  resume wait: conversation "
                f"{label_conversation(conversation_id)} disappeared"
            )
            return WAIT_MISSING
        except Exception as exc:
            print(f"  resume wait -haku ep\u00e4onnistui: {safe_error_label(exc)}")
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is not None and status != 409 and status not in TRANSIENT_STATUSES:
                return WAIT_PERMANENT
            if time.time() >= deadline or budget_exhausted():
                return WAIT_BUDGET if budget_exhausted() else WAIT_TIMEOUT
            time.sleep(min(interval, max(1, deadline - time.time())))
            continue

        sandbox_status = conversation.get("sandbox_status")
        print(f"  resume poll {attempt}: sandbox={sandbox_status}")
        if sandbox_status == "RUNNING":
            return WAIT_RUNNING
        if sandbox_status == "MISSING":
            return WAIT_MISSING
        if sandbox_status == "ERROR":
            return WAIT_ERROR
        if budget_exhausted():
            print("  resume wait: run budget ylitetty")
            return WAIT_BUDGET
        if time.time() >= deadline:
            print(f"  resume wait timeout after {timeout}s (sandbox={sandbox_status})")
            return WAIT_TIMEOUT
        time.sleep(min(interval, max(1, deadline - time.time())))


def parse_retry_after(headers, default=2.0, cap=30.0) -> float:
    """Kuuntele Retry-After -otsake, mutta \u00e4l\u00e4 koskaan odota liian kauan."""
    if not headers:
        return default
    try:
        raw = headers.get("Retry-After") or headers.get("retry-after")
    except Exception:
        return default
    if raw is None:
        return default
    try:
        return max(0.0, min(float(str(raw).strip()), cap))
    except Exception:
        return default


def send_nudge(base_url, headers, conversation_id, text, dry_run, conversation=None):
    """Send a user nudge to an existing conversation, with runtime fallback.

    Returns NUDGE_SENT, NUDGE_TRANSIENT, or NUDGE_PERMANENT. A transient
    failure is retried by the next keepalive pass; it is not conversation loss.
    """
    if dry_run:
        print("  DRY-RUN: nudgea ei lähetetty")
        return NUDGE_SENT
    if budget_exhausted():
        print("  nudge: run budget ylitetty -> nudgea ei lähetetä")
        return NUDGE_TRANSIENT

    payload = {
        "role": "user",
        "run": True,
        "content": [{"type": "text", "text": text}],
    }
    last_status = None
    last_error = None
    for attempt in (1, 2):
        try:
            r = _api_post(
                f"{base_url}/api/v1/app-conversations/{conversation_id}/send-message",
                headers=headers,
                timeout=30,
                json=payload,
            )
            if r.status_code < 300:
                print(f"  send-message OK (HTTP {r.status_code})")
                return NUDGE_SENT
            print(f"  send-message -> HTTP {r.status_code}")
            last_status = r.status_code
            if attempt == 1 and r.status_code in TRANSIENT_STATUSES:
                delay = parse_retry_after(getattr(r, "headers", None))
                if delay <= min(30.0, budget_remaining()):
                    print(
                        f"  send-message transient virhe -> "
                        f"uusi yritys {delay:.1f}s kuluttua"
                    )
                    time.sleep(delay)
                    continue
        except Exception as exc:
            last_error = exc
            print(f"  send-message virhe: {safe_error_label(exc)}")
        break

    # Arkistoitu tai poistettu conversation: sandboxia ei ole enää olemassa,
    # joten nudge ei voi koskaan mennä läpi. Kutsuja hoitaa korvauksen.
    if last_status in GONE_STATUSES:
        raise ConversationNotFound(conversation_id)

    transient = (
        last_error is not None
        or last_status == 409
        or last_status in TRANSIENT_STATUSES
    )

    # 409 tarkoittaa, että sandbox ei ole valmis vastaanottamaan viestiä:
    # kokeillaan vielä runtime-fallbackia ennen kuin todetaan, ettei nudge
    # mennyt läpi.
    conv = conversation or {}
    conv_url = (conv.get("conversation_url") or "").rstrip("/")
    session_key = conv.get("session_api_key") or ""
    if not conv_url or not session_key:
        print("  fallback: conversation_url/session_api_key puuttuu")
        return NUDGE_TRANSIENT if transient else NUDGE_PERMANENT

    try:
        rh = {"X-Session-API-Key": session_key, "Content-Type": "application/json"}
        r = _api_post(
            f"{conv_url}/events",
            headers=rh,
            timeout=30,
            json=payload,
        )
        if r.status_code < 300:
            print(f"  runtime events OK (HTTP {r.status_code})")
            try:
                rr = _api_post(
                    f"{conv_url}/run",
                    headers=rh,
                    timeout=15,
                )
                print(f"  runtime run -> {rr.status_code}")
            except Exception as exc:
                print(f"  runtime run virhe: {safe_error_label(exc)}")
                return NUDGE_TRANSIENT
            # 409 means a run is already in progress; the queued event will be
            # picked up by it. Any other failure means the nudge was stored but
            # not started, so it must not be reported as sent.
            if rr.status_code < 300 or rr.status_code == 409:
                return NUDGE_SENT
            if rr.status_code in TRANSIENT_STATUSES:
                return NUDGE_TRANSIENT
            return NUDGE_PERMANENT
        print(f"  runtime events -> HTTP {r.status_code}")
        if r.status_code in GONE_STATUSES:
            raise ConversationNotFound(conversation_id)
        if r.status_code == 409 or r.status_code in TRANSIENT_STATUSES:
            return NUDGE_TRANSIENT
        return NUDGE_PERMANENT
    except ConversationNotFound:
        raise
    except Exception as exc:
        print(f"  runtime fallback virhe: {safe_error_label(exc)}")
        return NUDGE_TRANSIENT


def start_conversation(base_url, headers, repository, text, dry_run, poll_attempts=12):
    """Start a replacement conversation through the OpenHands V1 API.

    V1 creation is asynchronous: POST creates a start task and the
    conversation ID becomes available when that task reaches READY.
    """
    if not repository:
        print("  start: selected_repository puuttuu")
        return None
    if dry_run:
        print(f"  DRY-RUN: uusi conversation -> {label_repository(repository)}")
        return "DRY-RUN"
    if budget_exhausted():
        print("  start: run budget ylitetty -> uutta conversationia ei luoda")
        return "budget-exhausted"

    # Myös uusi conversation nimetään repositorion nimellä, jotta otsikosta
    # näkee heti mikä repo on työstössä.
    title = desired_conversation_title("", repository) or repository_short_name(
        repository
    )
    payload = {
        "initial_message": {"content": [{"type": "text", "text": text}]},
        "selected_repository": repository,
        "title": title,
    }
    task = None
    for attempt in range(1, START_RETRY_ATTEMPTS + 1):
        try:
            r = _api_post(
                f"{base_url}/api/v1/app-conversations",
                headers=headers,
                timeout=45,
                json=payload,
            )
            status_code = getattr(r, "status_code", 200)
            if (
                status_code in TRANSIENT_STATUSES
                and attempt < START_RETRY_ATTEMPTS
            ):
                delay = _get_retry_delay(getattr(r, "headers", None))
                if budget_exhausted() or delay > budget_remaining():
                    print("  start epäonnistui: run budget ylitetty")
                    return None
                if has_recent_start_task(base_url, headers, repository):
                    print(
                        "  start: aiempi start-task löytyy -> "
                        "ei yritetä uudelleen"
                    )
                    return "replacement-start-skipped"
                print(
                    f"  start: tilapäinen HTTP {status_code} -> "
                    f"uusi yritys {delay:.1f}s kuluttua"
                )
                time.sleep(delay)
                continue
            r.raise_for_status()
            task = r.json()
            break
        except RequestsHTTPError as exc:
            status_code = getattr(
                getattr(exc, "response", None), "status_code", None
            )
            if (
                status_code in TRANSIENT_STATUSES
                and attempt < START_RETRY_ATTEMPTS
            ):
                delay = _get_retry_delay(
                    getattr(getattr(exc, "response", None), "headers", None)
                )
                if budget_exhausted() or delay > budget_remaining():
                    print(f"  start epäonnistui: {safe_error_label(exc)}")
                    return None
                if has_recent_start_task(base_url, headers, repository):
                    print(
                        "  start: aiempi start-task löytyy -> "
                        "ei yritetä uudelleen"
                    )
                    return "replacement-start-skipped"
                print(
                    f"  start: tilapäinen HTTP {status_code} -> "
                    f"uusi yritys {delay:.1f}s kuluttua"
                )
                time.sleep(delay)
                continue
            print(f"  start epäonnistui: {safe_error_label(exc)}")
            return None
        except RequestsRequestException as exc:
            if attempt >= START_RETRY_ATTEMPTS:
                print(f"  start epäonnistui: {safe_error_label(exc)}")
                return None
            if budget_exhausted() or START_RETRY_DELAY > budget_remaining():
                print(f"  start epäonnistui: {safe_error_label(exc)}")
                return None
            if has_recent_start_task(base_url, headers, repository):
                print(
                    "  start: aiempi start-task löytyy -> "
                    "ei yritetä uudelleen"
                )
                return "replacement-start-skipped"
            print(
                f"  start: verkkovirhe ({safe_error_label(exc)}) -> "
                f"uusi yritys {START_RETRY_DELAY:.1f}s kuluttua"
            )
            time.sleep(START_RETRY_DELAY)
        except Exception as exc:
            print(f"  start epäonnistui: {safe_error_label(exc)}")
            return None
    if task is None:
        print("  start epäonnistui: yritykset loppuivat")
        return None
    try:
        task_id = task.get("id")
        conversation_id = task.get("app_conversation_id")
        status = task.get("status")
        print(f"  start -> status={status} task={label_conversation(task_id)} conversation={label_conversation(conversation_id)}")

        if conversation_id:
            return conversation_id
        if not task_id:
            print("  start: response ei sisältänyt start-task ID:tä")
            return None

        for attempt in range(poll_attempts):
            if budget_exhausted():
                print("  start-task: run budget ylitetty -> lopetetaan odotus")
                return "budget-exhausted"
            time.sleep(5)
            tasks = None
            for get_attempt in range(1, GET_RETRY_ATTEMPTS + 1):
                try:
                    r = _api_get(
                        f"{base_url}/api/v1/app-conversations/start-tasks",
                        headers=headers,
                        params={"ids": task_id},
                        timeout=30,
                    )
                    status_code = getattr(r, "status_code", 200)
                    if (
                        status_code in TRANSIENT_STATUSES
                        and get_attempt < GET_RETRY_ATTEMPTS
                    ):
                        delay = _get_retry_delay(getattr(r, "headers", None))
                        if budget_exhausted() or delay > budget_remaining():
                            return "budget-exhausted"
                        time.sleep(delay)
                        continue
                    r.raise_for_status()
                    tasks = r.json()
                    break
                except RequestsHTTPError as exc:
                    status_code = getattr(
                        getattr(exc, "response", None), "status_code", None
                    )
                    if (
                        status_code in TRANSIENT_STATUSES
                        and get_attempt < GET_RETRY_ATTEMPTS
                    ):
                        delay = _get_retry_delay(
                            getattr(getattr(exc, "response", None), "headers", None)
                        )
                        if budget_exhausted() or delay > budget_remaining():
                            return "budget-exhausted"
                        time.sleep(delay)
                        continue
                    raise
                except RequestsRequestException:
                    if get_attempt >= GET_RETRY_ATTEMPTS:
                        raise
                    if budget_exhausted() or GET_RETRY_DELAY > budget_remaining():
                        return "budget-exhausted"
                    time.sleep(GET_RETRY_DELAY)
            if tasks is None:
                continue
            if isinstance(tasks, list):
                item = next(
                    (
                        task
                        for task in tasks
                        if isinstance(task, dict) and task.get("id") == task_id
                    ),
                    None,
                )
            else:
                item = tasks
            if not isinstance(item, dict):
                continue
            if item.get("id") and item.get("id") != task_id:
                continue
            status = item.get("status")
            conversation_id = item.get("app_conversation_id")
            print(f"  start-task poll {attempt + 1}/{poll_attempts}: {status}")
            if status == "READY" and conversation_id:
                print(f"  uusi conversation valmis: {label_conversation(conversation_id)}")
                return conversation_id
            if status == "ERROR":
                print("  start-task ERROR (details redacted)")
                return None
        print("  start-task timeout; uusi conversation valmistuu mahdollisesti myöhemmin")
        return None
    except Exception as exc:
        print(f"  start ep\u00e4onnistui: {safe_error_label(exc)}")
        return None



def _repository_from_start_task(task):
    """Extract the selected repository from an OpenHands start-task payload."""
    if not isinstance(task, dict):
        return ""
    repository = task.get("selected_repository")
    if isinstance(repository, str):
        return repository.strip()

    request = task.get("request")
    if isinstance(request, str):
        try:
            request = json.loads(request)
        except json.JSONDecodeError:
            request = None

    if isinstance(request, dict):
        repository = request.get("selected_repository") or request.get("repository")
        if isinstance(repository, str):
            return repository.strip()
    return ""


def has_recent_start_task(
    base_url, headers, repository, lookback_seconds=1800, limit=50
):
    """Return whether a recent non-terminal start task targets this repository.

    A successful conversation-start request can temporarily exist only as a
    start-task before the conversation is visible to discovery. Checking these
    tasks prevents a scheduled retry from creating a duplicate conversation.

    Search failures fail closed: a replacement is skipped rather than risking
    another concurrent OpenHands conversation for the same repository.
    """
    if not repository:
        return False

    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        seconds=lookback_seconds
    )
    try:
        response = _api_get(
            f"{base_url}/api/v1/app-conversations/start-tasks/search",
            headers=headers,
            params={
                "limit": limit,
                "created_at__gte": since.isoformat(timespec="milliseconds").replace(
                    "+00:00", "Z"
                ),
            },
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()

        if isinstance(payload, dict):
            items = payload.get("items") or payload.get("results") or []
        elif isinstance(payload, list):
            items = payload
        else:
            items = []

        terminal_statuses = {
            "ERROR",
            "FAILED",
            "CANCELLED",
            "CANCELED",
            "COMPLETED",
            "DONE",
        }
        for task in items:
            if not isinstance(task, dict):
                continue
            status = str(task.get("status", "")).upper()
            if not status or status in terminal_statuses:
                continue
            # READY without a conversation id is not a usable replacement.
            if status == "READY" and not task.get("app_conversation_id"):
                continue
            if (
                normalize_repository_name(_repository_from_start_task(task))
                == normalize_repository_name(repository)
            ):
                print(
                    f"  start-task: aktiivinen/recent l\u00f6ytyy jo: "
                    f"{label_repository(repository)} ({status})"
                )
                return True

        return False
    except Exception as exc:
        print(
            f"  start-task-haku epäonnistui: {safe_error_label(exc)} -> "
            "oletetaan start olevan mahdollinen ja estetään uusi"
        )
        return True


def check_conversation(base_url, headers, conv_id, args, state):
    if getattr(args, "once", False) and getattr(args, "repository_budget", 0) > 0:
        set_repository_deadline(args.repository_budget)
    else:
        clear_repository_deadline()
    if budget_exhausted():
        print("  conversation-tarkistus: run budget ylitetty -> ei haeta")
        return "budget-exhausted"
    dry_run = args.dry_run
    nudges = state["nudges"].get(conv_id, 0)
    try:
        conversation = get_conversation(base_url, headers, conv_id)
        sandbox_status = conversation.get("sandbox_status")
        execution_status = conversation.get("execution_status")
        updated_at = conversation.get("updated_at", "")
        title = conversation.get("title", "")
        repository = conversation.get("selected_repository", "")
        sandbox_id = conversation.get("sandbox_id", "")
        now = time.time()
        updated_ts = parse_updated_at(updated_at)
        activity_ts = updated_ts
        if execution_status != "running" and sandbox_status in ("RUNNING", "PAUSED", "ERROR"):
            activity_ts = latest_activity_ts(base_url, headers, conv_id, updated_ts)
        idle_for = max(0, int(now - activity_ts)) if activity_ts else None
        nudge_after = nudge_threshold(args)
        ts = datetime.datetime.now().isoformat(timespec="seconds")
        idle_text = f"{idle_for}s idle" if idle_for is not None else "idle unknown"
        print(
            f"[{ts}] [{label_conversation(conv_id)}] sandbox={sandbox_status} "
            f"exec={execution_status} {idle_text} title={label_title(title)}"
        )

        # Otsikko kertoo mikä repo on työstössä; ei kirjoiteta mitään dry-runissa
        # eikä silloin kun otsikko on jo kunnossa.
        sync_conversation_title(
            base_url, headers, conv_id, repository, title, args
        )

        if sandbox_status == "MISSING":
            if not args.no_done_check:
                recent = fetch_recent_events(base_url, headers, conv_id)
                if recent is not None and is_stop_message(recent, args.nudge_mode):
                    return "done"
            print("  Sandbox MISSING: canonical conversation is lost")
            return "sandbox-missing"

        if sandbox_status == "ERROR":
            # Sandbox ERROR is recoverable in practice: keep the same conversation
            # and use the normal execution-idle nudge path below.
            pass

        if sandbox_status == "PAUSED":
            # Jos resume vahvistetaan tällä kierroksella RUNNING-tilaan, nudge
            # saa lähteä heti: outcome on silloin "resumed->nudged".
            resume_prefix = ""
            resume_key = retry_state_key(conv_id)
            last_resume = state["last_resume"].get(resume_key, 0.0)
            if now - last_resume >= args.resume_cooldown:
                if budget_exhausted():
                    print("  Resume: run budget ylitetty -> ei yritetä")
                    return "budget-exhausted"
                print("  Sandbox PAUSED -> resume...")
                resumed = try_resume(base_url, headers, sandbox_id, dry_run)
                state["last_resume"][resume_key] = now
                if resumed == RESUME_GONE:
                    print(
                        "  Resume: sandbox on kadonnut -> "
                        "conversation palautetaan"
                    )
                    return "sandbox-missing"
                if resumed == RESUME_TRANSIENT:
                    print(
                        "  Resume epäonnistui tilapäisesti -> "
                        "yritetään seuraavalla keepalive-kierroksella"
                    )
                    return "resume-retry"
                if resumed != RESUME_OK:
                    print(
                        "  Resume ei onnistunut -> "
                        "odotetaan seuraavaa keepalive-kierrosta"
                    )
                    return "resume-failed"
                if dry_run:
                    print("  DRY-RUN: sandboxin palautumista ei odotettu")
                    return "resumed"
                wait_status = wait_for_resumed_sandbox(
                    base_url,
                    headers,
                    conv_id,
                    sandbox_id,
                    timeout=args.resume_wait_seconds,
                    interval=args.resume_poll_interval,
                )
                if wait_status != WAIT_RUNNING:
                    if wait_status == WAIT_BUDGET:
                        print("  Resume wait: run budget ylitetty")
                        return "budget-exhausted"
                    if wait_status == WAIT_MISSING:
                        print("  Resume wait: conversation katosi")
                        return "not-found"
                    if wait_status in (WAIT_ERROR, WAIT_PERMANENT):
                        print(
                            f"  Resume wait epäonnistui ({wait_status}) -> "
                            "conversation jää riskitilaan"
                        )
                        return "resume-failed"
                    print(
                        "  Sandbox ei ehtinyt RUNNING-tilaan -> "
                        "odotetaan seuraavaa keepalive-kierrosta"
                    )
                    return "resuming"
                # Nudge is allowed only after the configured idle threshold.
                # latest_activity_ts prefers event history over updated_at, so a
                # resume timestamp won't restart the idle clock on the next run.
                if idle_for is not None and idle_for < nudge_after:
                    print(
                        f"  Resume valmis, mutta idle {idle_for}s < "
                        f"{nudge_after}s -> nudge jää seuraavalle kierrokselle"
                    )
                    return "resumed"
                print(
                    "  Resume valmis ja idle-raja ylitetty -> "
                    "nudge samalla kierroksella"
                )
                resume_prefix = "resumed->"

            if idle_for is None:
                print(
                    "  Idle-aikaa ei voitu mitata (PAUSED) -> "
                    "käsitellään idle-timeoutina"
                )
                idle_for = nudge_after

            if idle_for >= nudge_after:
                if budget_exhausted():
                    print("  Nudge: run budget ylitetty -> ei lähetetä")
                    return "budget-exhausted"
                nudge_text = args.nudge
                if not args.no_done_check:
                    recent = fetch_recent_events(base_url, headers, conv_id)
                    if recent is not None and is_stop_message(recent, args.nudge_mode):
                        return resume_prefix + "done"
                    if count_trailing_user_messages(recent) >= args.max_stalled_nudges:
                        print(
                            "  PAUSED: agentti ei vastaa nudgeihin -> "
                            "conversation on jumissa, vaaditaan palautus."
                        )
                        return resume_prefix + "stalled"
                    nudge_text = select_nudge_text(args, recent)
                nudge_result = send_nudge(
                    base_url, headers, conv_id, nudge_text, dry_run, conversation
                )
                if nudge_result == NUDGE_SENT:
                    state["nudges"][conv_id] = nudges + 1
                    return resume_prefix + ("dry-nudge" if dry_run else "nudged")
                if nudge_result == NUDGE_TRANSIENT:
                    return resume_prefix + "nudge-retry"
                return resume_prefix + "nudge-failed"
            return resume_prefix + "paused"

        if sandbox_status == "STARTING":
            # Conversation age is not sandbox age: an old conversation can
            # legitimately have a newly resumed sandbox. Use updated_at as the
            # best available proxy for a recent state transition.
            starting_since = parse_updated_at(conversation.get("updated_at", ""))
            startup_timeout = max(600, getattr(args, "resume_wait_seconds", 90) * 2)
            if starting_since and now - starting_since >= startup_timeout:
                print(
                    f"  Sandbox STARTING yli {startup_timeout}s -> "
                    "recoveroidaan jumittunut käynnistys"
                )
                return "starting-stuck"
            return "starting"
        if sandbox_status not in ("RUNNING", "ERROR"):
            return "not-running"
        if execution_status == "running":
            return "running"
        if execution_status == "waiting_for_confirmation":
            return "confirmation"

        if execution_status in ("paused", "finished", "idle", "stuck", "error", None):
            if idle_for is None:
                print(
                    f"  Idle-aikaa ei voitu mitata "
                    f"(sandbox={sandbox_status} exec={execution_status}) "
                    f"-> käsitellään idle-timeoutina"
                )
                idle_for = nudge_after
            elif idle_for < nudge_after:
                print(f"  Ei viel\u00e4 idle: {idle_for}s / {nudge_after}s")
                return "idle-wait"
            nudge_text = args.nudge
            if not args.no_done_check:
                recent = fetch_recent_events(base_url, headers, conv_id)
                if recent is not None and is_stop_message(recent, args.nudge_mode):
                    return "done"
                if recent is not None and latest_agent_is_stop_token(recent):
                    print(
                        "  Viimeisin agentin viesti on lopetusmerkki -> "
                        "ohjataan aloittamaan uusi feature."
                    )
                if count_trailing_user_messages(recent) >= args.max_stalled_nudges:
                    print(
                        f"  Agentti ei ole vastannut "
                        f"{count_trailing_user_messages(recent)} nudgeen -> "
                        "conversation on jumissa, vaaditaan palautus."
                    )
                    return "stalled"
                nudge_text = select_nudge_text(args, recent)
            print(f"  Pys\u00e4htynyt ({execution_status}), {idle_for}s idle -> nudge")
            if budget_exhausted():
                print("  Nudge: run budget ylitetty -> ei lähetetä")
                return "budget-exhausted"
            nudge_result = send_nudge(
                base_url, headers, conv_id, nudge_text, dry_run, conversation
            )
            if nudge_result == NUDGE_SENT:
                state["nudges"][conv_id] = nudges + 1
                return "dry-nudge" if dry_run else "nudged"
            if nudge_result == NUDGE_TRANSIENT:
                return "nudge-retry"
            return "nudge-failed"
        return "idle-unknown"
    except ConversationNotFound:
        print(f"  Conversation {label_conversation(conv_id)} ei en\u00e4\u00e4 l\u00f6ydy -> fallback sallittu")
        return "not-found"
    except requests.HTTPError as exc:
        print(f"  HTTP-virhe: {safe_error_label(exc)}")
        return "http-error"
    except requests.RequestException as exc:
        print(f"  Network-virhe: {safe_error_label(exc)}")
        return "net-error"
    except Exception as exc:
        print(f"  Virhe: {safe_error_label(exc)}")
        return "error"


def recover_repository_after_loss(
    base_url, headers, repository, candidates, args, state
):
    """After canonical loss, reuse the newest older conversation if possible."""
    if budget_exhausted():
        print("  fallback: run budget ylitetty -> ei uusia yrityksiä")
        return "", "budget-exhausted"
    resume_retry = False
    resuming = False
    resume_failed = False
    cooldown = False
    for candidate in candidates[1:]:
        if budget_exhausted():
            print("  fallback: run budget ylitetty -> ei uusia yrityksiä")
            return "", "budget-exhausted"
        cid = (candidate.get("id") or "").strip()
        if not cid or candidate.get("sandbox_status") == "MISSING":
            continue

        print(
            f"  fallback: canonical menetetty -> kokeillaan vanhempaa "
            f"conversationia {label_conversation(cid)} "
            f"repo={label_repository(repository)}"
        )
        if candidate.get("sandbox_status") == "PAUSED":
            # This path is reached specifically because the canonical
            # conversation lost its sandbox. Resume the older conversation,
            # then wait for STARTING -> RUNNING before attempting a nudge.
            # Without this wait OpenHands can return 409 while the sandbox is
            # still starting, causing a false recovery failure.
            sandbox_id = candidate.get("sandbox_id") or ""
            resume_key = retry_state_key(cid)
            last_resume = state["last_resume"].get(resume_key, 0.0)
            if time.time() - last_resume < getattr(args, "resume_cooldown", 0):
                print("  fallback: resume cooldown -> ohitetaan")
                state.setdefault("resume_keep", set()).add(resume_key)
                cooldown = True
                continue
            resumed = try_resume(base_url, headers, sandbox_id, args.dry_run)
            if resumed == RESUME_GONE:
                print(
                    "  fallback: sandbox on kadonnut -> "
                    "jatketaan seuraavaan ehdokkaaseen"
                )
                continue
            state["last_resume"][resume_key] = time.time()
            state.setdefault("resume_keep", set()).add(resume_key)
            if resumed == RESUME_TRANSIENT:
                print(
                    "  fallback: resume epäonnistui tilapäisesti -> "
                    "yritetään seuraavalla kierroksella"
                )
                resume_retry = True
                continue
            if resumed != RESUME_OK:
                continue
            if not args.dry_run:
                wait_status = wait_for_resumed_sandbox(
                    base_url,
                    headers,
                    cid,
                    sandbox_id,
                    timeout=args.resume_wait_seconds,
                    interval=args.resume_poll_interval,
                )
                if wait_status == WAIT_BUDGET:
                    print("  fallback: run budget ylitetty resume-odossa")
                    return "", "budget-exhausted"
                if wait_status == WAIT_TIMEOUT:
                    print(
                        "  fallback: sandbox ei ehtinyt RUNNING-tilaan -> "
                        "odotetaan seuraavaa kierrosta"
                    )
                    resuming = True
                    continue
                if wait_status in (WAIT_ERROR, WAIT_PERMANENT):
                    print(
                        "  fallback: resume-odotus epäonnistui -> "
                        "conversation jää riskitilaan"
                    )
                    resume_failed = True
                    continue
                if wait_status == WAIT_MISSING:
                    print(
                        "  fallback: conversation katosi resume-odossa -> "
                        "jatketaan seuraavaan ehdokkaaseen"
                    )
                    continue
                if wait_status != WAIT_RUNNING:
                    continue

        outcome = check_conversation(base_url, headers, cid, args, state)
        if outcome in RECOVERY_OUTCOMES:
            continue

        print(
            f"  fallback conversation valittu: "
            f"{label_conversation(cid)} ({outcome})"
        )
        return cid, outcome

    if budget_exhausted():
        print("  fallback: run budget ylitetty ennen korvaavaa conversaatiota")
        return "", "budget-exhausted"

    if cooldown:
        if has_recent_start_task(
            base_url, headers, repository, limit=args.discover_limit
        ):
            return "", "replacement-start-skipped"
        print("  fallback: resume cooldown -> odotetaan, ei korvata")
        return "", "paused"

    if resume_failed:
        return "", "resume-failed"
    if resuming:
        return "", "resuming"
    if resume_retry:
        return "", "resume-retry"

    if has_recent_start_task(base_url, headers, repository, limit=args.discover_limit):
        return "", "replacement-start-skipped"

    replacement = start_conversation(
        base_url, headers, repository, args.nudge, args.dry_run
    )
    if replacement == "budget-exhausted":
        return "", "budget-exhausted"
    if replacement == "replacement-start-skipped":
        return "", "replacement-start-skipped"
    if replacement and replacement != "DRY-RUN":
        state["new_conversations"].add(replacement)
    return replacement or "", "sandbox-replaced" if replacement else "replacement-failed"


def collect_conversation_groups(
    base_url,
    headers,
    args,
    seed_ids,
    skip_ids,
    skip_repositories=None,
    excluded_repositories=None,
    skip_title_prefixes=None,
    excluded_probe_ids=None,
    only_repositories=None,
):
    if args.discover:
        discovered = discover_conversations(
            base_url,
            headers,
            limit=args.discover_limit,
            max_pages=args.discover_max_pages,
        )
        items = list(discovered)
        fleet_complete = discovered.complete
    else:
        items = []
        fleet_complete = False

    known_ids = {
        conversation_id_key(item.get("id"))
        for item in items
        if isinstance(item, dict)
    }

    for cid in seed_ids:
        if conversation_id_key(cid) in known_ids:
            continue
        if is_skipped_conversation_id(cid, skip_ids):
            print(f"  seed conversation ohitettu skip-listalla: {label_conversation(cid)}")
            continue
        try:
            item = get_conversation(base_url, headers, cid)
            items.append(item)
            known_ids.add(conversation_id_key(cid))
        except ConversationNotFound:
            print(
                f"  seed conversation ei en\u00e4\u00e4 l\u00f6ydy: "
                f"{label_conversation(cid)}"
            )
        except requests.RequestException as exc:
            print(
                f"  seed conversation -haku ep\u00e4onnistui "
                f"{label_conversation(cid)}: {safe_error_label(exc)}"
            )
        except Exception as exc:
            print(
                f"  seed conversation -haku ep\u00e4onnistui "
                f"{label_conversation(cid)}: {safe_error_label(exc)}"
            )

    groups = group_conversations_by_repository(
        items,
        skip_ids=skip_ids,
        skip_repositories=skip_repositories,
        excluded_repositories=excluded_repositories,
        skip_title_prefixes=skip_title_prefixes,
        excluded_probe_ids=excluded_probe_ids,
        only_repositories=only_repositories,
    )
    return groups, fleet_complete


def run_status(results):
    """Return the single status used by the report and the step summary."""
    if any(final_outcome(row[2]) in AT_RISK_OUTCOMES for row in results):
        return "at-risk"
    if any(final_outcome(row[2]) in NEEDS_HUMAN_OUTCOMES for row in results):
        return "needs-human"
    if any(final_outcome(row[2]) in IN_PROGRESS_OUTCOMES for row in results):
        return "in-progress"
    return "ok" if results else "empty"


def write_json_report(
    results, path, dry_run=False, discovery_complete=None,
    excluded_repositories=0, excluded_probes=0,
    run_budget=0, repository_budget=0, durations=None, api_calls=None,
):
    """Write a redacted, machine-readable run report. Return an error label or None."""
    if not path:
        return None
    at_risk = [
        row for row in results if final_outcome(row[2]) in AT_RISK_OUTCOMES
    ]
    needs_human = [
        row for row in results if final_outcome(row[2]) in NEEDS_HUMAN_OUTCOMES
    ]
    recovered = [
        row for row in results
        if len(outcome_parts(row[2])) > 1
        and final_outcome(row[2]) in RECOVERED_OUTCOMES
    ]
    in_progress = [
        row for row in results if final_outcome(row[2]) in IN_PROGRESS_OUTCOMES
    ]
    status = run_status(results)
    counts = {}
    for _, _, outcome in results:
        counts[outcome] = counts.get(outcome, 0) + 1
    attributed_api_calls = None
    if api_calls is not None:
        attributed_api_calls = sum(
            value for value in api_calls.values()
            if isinstance(value, int) and not isinstance(value, bool)
        )
    payload = {
        "schema_version": 1,
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(
            timespec="seconds"
        ),
        "run_id": os.getenv("GITHUB_RUN_ID", ""),
        "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT", ""),
        "dry_run": bool(dry_run),
        "discovery_complete": discovery_complete,
        "budget": {
            "run_seconds": int(run_budget),
            "repository_seconds": int(repository_budget),
        },
        "api_calls": int(API_CALLS),
        "api_calls_unattributed": (
            max(0, int(API_CALLS) - attributed_api_calls)
            if attributed_api_calls is not None else None
        ),
        "results": [
            {
                "repository": label_repository(repository),
                "conversation": label_conversation(cid) if cid else "",
                "outcome": outcome,
                "final_outcome": final_outcome(outcome),
                "at_risk": final_outcome(outcome) in AT_RISK_OUTCOMES,
                "needs_human": final_outcome(outcome) in NEEDS_HUMAN_OUTCOMES,
                "duration_seconds": (durations or {}).get(repository),
                "api_calls": (api_calls or {}).get(repository),
            }
            for repository, cid, outcome in results
        ],
        "summary": {
            "status": status,
            "total": len(results),
            "at_risk": len(at_risk),
            "needs_human": len(needs_human),
            "in_progress": len(in_progress),
            "recovered": len(recovered),
            "excluded_repositories": int(excluded_repositories),
            "excluded_probes": int(excluded_probes),
            "counts": counts,
        },
    }
    tmp_path = f"{path}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, path)
        return None
    except Exception as exc:
        print(f"  raportin kirjoitus epäonnistui: {safe_error_label(exc)}")
        return "report-error"


def emit_once_outputs(
    results, args, discovery_complete=None, excluded_repositories=0,
    excluded_probes=0, durations=None, api_calls=None,
):
    report_error = write_json_report(
        results,
        getattr(args, "report_json", ""),
        dry_run=getattr(args, "dry_run", False),
        discovery_complete=discovery_complete,
        excluded_repositories=excluded_repositories,
        excluded_probes=excluded_probes,
        run_budget=getattr(args, "run_budget", 0),
        repository_budget=getattr(args, "repository_budget", 0),
        durations=durations,
        api_calls=api_calls,
    )
    if report_error:
        results.append(("", "", report_error))
    summary_api = {"api_calls": api_calls} if api_calls else {}
    if durations:
        write_step_summary(
            results, excluded_repositories, excluded_probes, durations,
            **summary_api,
        )
    elif excluded_repositories or excluded_probes:
        write_step_summary(
            results, excluded_repositories, excluded_probes, **summary_api
        )
    else:
        write_step_summary(results)
    return results


def write_step_summary(
    results, excluded_repositories=0, excluded_probes=0, durations=None,
    api_calls=None,
):
    path = os.getenv("GITHUB_STEP_SUMMARY", "")
    if not path:
        return
    try:
        lines = [
            "### OpenHands keepalive",
            "",
            "| Repository | Conversation | Outcome |",
            "|---|---|---|",
        ]
        if durations is not None:
            lines[2] += " Duration |"
            lines[3] += "---|"
        if api_calls is not None:
            lines[2] += " API calls |"
            lines[3] += "---|"
        for repository, cid, outcome in results:
            row = (
                f"| `{label_repository(repository)}` | "
                f"`{label_conversation(cid) if cid else '-'}` | `{outcome}` |"
            )
            if durations is not None:
                duration = durations.get(repository)
                row += f" {duration:.1f}s |" if duration is not None else " - |"
            if api_calls is not None:
                calls = api_calls.get(repository)
                row += f" {calls} |" if calls is not None else " - |"
            lines.append(row)
        counts = {}
        for _, _, outcome in results:
            counts[outcome] = counts.get(outcome, 0) + 1
        lines.append("")
        lines.append(
            "Summary: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        )
        lines.append(f"Status: `{run_status(results)}`")
        if excluded_repositories or excluded_probes:
            lines.append(
                f"Excluded by scope: {excluded_repositories} repositories, "
                f"{excluded_probes} probe conversations"
            )

        at_risk = [
            (r, c, o) for r, c, o in results if final_outcome(o) in AT_RISK_OUTCOMES
        ]
        needs_human = [
            (r, c, o) for r, c, o in results if final_outcome(o) in NEEDS_HUMAN_OUTCOMES
        ]
        in_progress = [
            (r, c, o) for r, c, o in results if final_outcome(o) in IN_PROGRESS_OUTCOMES
        ]

        for title, entries in (
            (f"At risk ({len(at_risk)})", at_risk),
            (f"Needs human ({len(needs_human)})", needs_human),
            (f"In progress ({len(in_progress)})", in_progress),
        ):
            lines.append("")
            lines.append(f"**{title}**")
            if not entries:
                lines.append("- none")
                continue
            for repository, cid, outcome in entries:
                lines.append(
                    f"- `{label_repository(repository)}` / "
                    f"`{label_conversation(cid) if cid else '-'}` -> `{outcome}`"
                )

        recovered = [
            (r, c, o) for r, c, o in results
            if len(outcome_parts(o)) > 1
            and final_outcome(o) in RECOVERED_OUTCOMES
        ]
        lines.append("")
        lines.append(f"**Recovered ({len(recovered)})**")
        if not recovered:
            lines.append("- none")
        else:
            for repository, cid, outcome in recovered:
                lines.append(
                    f"- `{label_repository(repository)}` / "
                    f"`{label_conversation(cid) if cid else '-'}` -> `{outcome}`"
                )

        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception as exc:
        print(f"  step summary ep\u00e4onnistui: {safe_error_label(exc)}")


def fair_repository_order(repositories, run_number=None, now=None):
    """Rotate the first repository by run so budget limits cannot starve a fixed tail.

    GitHub Actions supplies a monotonically increasing run number for this
    workflow. Outside Actions, use the current 15-minute bucket as a fallback.
    Sorting first keeps each rotation deterministic and easy to test.
    """
    ordered = sorted(set(repositories or []))
    if len(ordered) < 2:
        return ordered
    try:
        seed = int(run_number)
    except (TypeError, ValueError):
        clock = time.time() if now is None else float(now)
        seed = int(clock // 900)
    offset = seed % len(ordered)
    return ordered[offset:] + ordered[:offset]


def validate_args(args):
    """Reject configurations that would make a run unsafe or meaningless."""
    if not args.base_url.strip():
        print("--base-url ei voi olla tyhjä", file=sys.stderr)
        sys.exit(2)
    if not args.base_url.strip().lower().startswith(("http://", "https://")):
        print("--base-url pitää alkaa http:// tai https://", file=sys.stderr)
        sys.exit(2)
    try:
        parsed_base_url = urlparse(args.base_url)
    except ValueError:
        print("--base-url ei ole kelvollinen URL", file=sys.stderr)
        sys.exit(2)
    if not parsed_base_url.hostname:
        print("--base-url ei sisällä palvelimen nimeä", file=sys.stderr)
        sys.exit(2)
    if parsed_base_url.scheme.lower() != "https" and parsed_base_url.hostname not in (
        "localhost",
        "127.0.0.1",
        "::1",
    ):
        print(
            "--base-url pitää käyttää https:// (paitsi localhostissa)",
            file=sys.stderr,
        )
        sys.exit(2)
    try:
        parsed_base_url.port
    except ValueError:
        print("--base-url sisältää virheellisen portin", file=sys.stderr)
        sys.exit(2)
    if parsed_base_url.username or parsed_base_url.password:
        print(
            "--base-url ei saa sisältää käyttäjätunnusta tai salasanaa",
            file=sys.stderr,
        )
        sys.exit(2)
    if parsed_base_url.query or parsed_base_url.fragment:
        print(
            "--base-url ei saa sisältää queryä tai fragmenttia",
            file=sys.stderr,
        )
        sys.exit(2)
    if invalid_skip_repository_entries():
        print(
            "OPENHANDS_SKIP_REPOSITORIES sisältää virheellisiä merkintöjä "
            "(odotettu muoto owner/repo tai owner/*)",
            file=sys.stderr,
        )
        sys.exit(2)
    if invalid_only_repository_entries():
        print(
            "OPENHANDS_ONLY_REPOSITORIES sisältää virheellisiä merkintöjä "
            "(odotettu muoto owner/repo tai owner/*)",
            file=sys.stderr,
        )
        sys.exit(2)
    if args.idle_timeout <= 0:
        print("--idle-timeout pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)
    if args.min_nudge_interval <= 0:
        print("--min-nudge-interval pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)
    if args.max_stalled_nudges <= 0:
        print("--max-stalled-nudges pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "discover_limit", 50) <= 0:
        print("--discover-limit pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "discover_max_pages", 100) <= 0:
        print("--discover-max-pages pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "interval", 120) <= 0:
        print("--interval pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "resume_cooldown", 900) < 0:
        print("--resume-cooldown ei voi olla negatiivinen", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "resume_wait_seconds", 90) <= 0:
        print("--resume-wait-seconds pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "resume_poll_interval", 5) <= 0:
        print("--resume-poll-interval pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "run_budget", 0) < 0:
        print("--run-budget ei voi olla negatiivinen", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "repository_budget", 0) < 0:
        print("--repository-budget ei voi olla negatiivinen", file=sys.stderr)
        sys.exit(2)
    if (
        getattr(args, "repository_budget", 0) > 0
        and getattr(args, "run_budget", 0) > 0
        and getattr(args, "repository_budget", 0) > getattr(args, "run_budget", 0)
    ):
        print(
            "--repository-budget ei voi ylittää --run-budget",
            file=sys.stderr,
        )
        sys.exit(2)
    if getattr(args, "repository_budget", 0) > 0 and not getattr(args, "once", False):
        print("--repository-budget vaatii --once", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "report_json", "") and not args.once:
        print("--report-json vaatii --once", file=sys.stderr)
        sys.exit(2)
    if getattr(args, "retry_alert_after", 4) <= 0:
        print("--retry-alert-after pit\u00e4\u00e4 olla > 0", file=sys.stderr)
        sys.exit(2)


def print_effective_config(args):
    """Print non-secret settings so a deployment can be checked without a run."""
    print("--- effective configuration ---")
    print(f"base_url: {args.base_url.rstrip('/')}")
    print(f"api_key: {'set' if os.getenv('OPENHANDS_API_KEY', '').strip() else 'missing'}")
    print(f"nudge_mode: {args.nudge_mode}")
    print(f"once: {bool(args.once)}")
    print(f"dry_run: {bool(args.dry_run)}")
    print(f"discover: {bool(args.discover)}")
    print(f"idle_timeout: {args.idle_timeout}s")
    print(f"min_nudge_interval: {args.min_nudge_interval}s")
    print(f"nudge_threshold: {nudge_threshold(args)}s")
    print(f"max_stalled_nudges: {args.max_stalled_nudges}")
    print(f"resume_cooldown: {args.resume_cooldown}s")
    print(f"resume_wait_seconds: {args.resume_wait_seconds}s")
    print(f"resume_poll_interval: {args.resume_poll_interval}s")
    print(f"run_budget: {args.run_budget}s")
    print(f"repository_budget: {args.repository_budget}s")
    print(f"retry_alert_after: {args.retry_alert_after}")
    print(f"discover_limit: {args.discover_limit}")
    print(f"discover_max_pages: {args.discover_max_pages}")
    print(f"seed_ids: {len(resolve_conversation_ids(args))}")
    print(f"skip_ids: {len(resolve_skip_ids())}")
    print(f"skip_repositories: {len(resolve_skip_repositories())}")
    print(f"only_repositories: {len(resolve_only_repositories())}")
    print(f"skip_title_prefixes: {len(resolve_skip_title_prefixes())}")
    print(f"interval: {args.interval}s")
    print(f"title_sync: {bool(args.title_sync)}")
    print(f"no_done_check: {bool(args.no_done_check)}")
    print(f"fail_on_attention: {bool(args.fail_on_attention)}")
    print(f"fail_on_risk: {bool(args.fail_on_risk)}")
    print(f"state_file: {args.state_file or '-'}")
    print(f"report_json: {args.report_json or '-'}")


def main():
    global VERBOSE
    reset_api_calls()
    args = parse_args()
    # GitHub Actions logs are public; never allow verbose output there.
    VERBOSE = bool(args.verbose) and os.getenv("GITHUB_ACTIONS", "").lower() != "true"
    if getattr(args, "check_config", False):
        validate_args(args)
        print_effective_config(args)
        return
    api_key = os.getenv("OPENHANDS_API_KEY", "").strip()
    if not api_key:
        print("OPENHANDS_API_KEY puuttuu", file=sys.stderr)
        sys.exit(2)
    validate_args(args)
    retry_alert_after = getattr(args, "retry_alert_after", 4)
    state_file = getattr(args, "state_file", "")
    dry_run = getattr(args, "dry_run", False)

    base_url = args.base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    state_error = ""
    if args.once and not dry_run:
        try:
            retry_streaks, last_resume = load_state(state_file)
        except StateFileError as exc:
            state_error = str(exc)
            print(
                f"  tilan luku epäonnistui: {state_error} -> "
                "jatketaan puhtaalla tilalla"
            )
            retry_streaks, last_resume = {}, {}
    else:
        retry_streaks, last_resume = {}, {}
    state = {
        "nudges": {},
        "last_resume": last_resume,
        "new_conversations": set(),
        "resume_keep": set(),
    }
    seed_ids = resolve_conversation_ids(args)
    skip_ids = resolve_skip_ids()
    skip_repositories = resolve_skip_repositories()
    only_repositories = resolve_only_repositories()
    skip_title_prefixes = resolve_skip_title_prefixes()
    excluded_repositories = set()
    excluded_probe_ids = set()

    # Aikabudjetti vain --once-ajoon: pit\u00e4\u00e4 huolen ett\u00e4 yhteenveto ehtii
    # synty\u00e4 ennen jobin timeoutia.
    clear_repository_deadline()
    if args.once and args.run_budget > 0:
        set_budget_deadline(time.monotonic() + args.run_budget)

    groups, fleet_complete = collect_conversation_groups(
        base_url,
        headers,
        args,
        seed_ids=seed_ids,
        skip_ids=skip_ids,
        skip_repositories=skip_repositories,
        excluded_repositories=excluded_repositories,
        skip_title_prefixes=skip_title_prefixes,
        excluded_probe_ids=excluded_probe_ids,
        only_repositories=only_repositories,
    )
    latest = select_latest_per_repository(groups)
    discovery_complete = fleet_complete if getattr(args, "discover", False) else None

    if not latest:
        if excluded_repositories or excluded_probe_ids:
            print(
                "No keepalive conversations remain after exclusions "
                f"({len(excluded_repositories)} repositories, "
                f"{len(excluded_probe_ids)} probe sessions)."
            )
            if args.once:
                results = []
                if getattr(args, "discover", False) and not fleet_complete:
                    results.append(("", "", "discovery-incomplete"))
                results = emit_once_outputs(
                    results, args, discovery_complete,
                    len(excluded_repositories), len(excluded_probe_ids),
                )
                if results and getattr(args, "fail_on_risk", False):
                    print(
                        "  discovery on puutteellinen eik\u00e4 yht\u00e4\u00e4n "
                        "hallittavaa conversationia l\u00f6ytynyt -> "
                        "keepalive-ajo ep\u00e4onnistuu.",
                        file=sys.stderr,
                    )
                    sys.exit(4)
            return
        if args.once:
            results = emit_once_outputs([], args, discovery_complete)
            if results and getattr(args, "fail_on_risk", False):
                print(
                    "  yht\u00e4\u00e4n hallittavaa conversationia ei l\u00f6ytynyt -> "
                    "keepalive-ajo ep\u00e4onnistuu.",
                    file=sys.stderr,
                )
                sys.exit(4)
        print("Ei hallittavia conversationeita l\u00f6ydetty.", file=sys.stderr)
        sys.exit(2)

    register_repository_labels(latest)

    print("--- OpenHands keepalive ---")
    print(f"nudge-mode: {args.nudge_mode}")
    print(f"discover: {bool(args.discover)}")
    print(f"repositories: {len(latest)}")
    for repository, candidate in sorted(latest.items()):
        print(
            f"  - {label_repository(repository)}: "
            f"{label_conversation(candidate.get('id', ''))} "
            f"created={candidate.get('created_at') or '-'} "
            f"sandbox={candidate.get('sandbox_status')}"
        )
    print(f"idle timeout: {args.idle_timeout}s")
    print(f"nudge threshold: {nudge_threshold(args)}s")
    print(f"run budget: {args.run_budget}s")
    if args.dry_run:
        print("DRY-RUN")
    print()

    results = []
    if args.discover and not fleet_complete:
        print(
            "  discover: lista on puutteellinen -> ajetaan löydetyt, "
            "mutta ajo merkitään riskitilaan"
        )
        results.append(("", "", "discovery-incomplete"))
    durations = {}
    api_calls = {}
    repository_order = fair_repository_order(
        groups, run_number=os.getenv("GITHUB_RUN_NUMBER")
    )
    if len(repository_order) > 1:
        first_repo = repository_order[0]
        print(
            "repository priority rotates by run to prevent budget starvation "
            f"(first: {label_repository(first_repo)})"
        )
    for repository in repository_order:
        started = time.monotonic()
        calls_started = API_CALLS
        # A per-repository deadline belongs to the previous iteration; clear it
        # before the global pre-check so one slow repository cannot skip the tail.
        clear_repository_deadline()
        if budget_exhausted():
            print(
                f"  run budget ({args.run_budget}s) ylitetty -> "
                "loput repositoriot j\u00e4\u00e4v\u00e4t seuraavalle ajolle"
            )
            results.append((repository, "", "budget-exhausted"))
            durations[repository] = round(time.monotonic() - started, 3)
            api_calls[repository] = API_CALLS - calls_started
            continue

        candidates = groups[repository]
        canonical = latest.get(repository) or candidates[0]
        ordered = order_candidates(canonical, candidates)
        cid = (canonical.get("id") or "").strip()
        outcome = check_conversation(base_url, headers, cid, args, state)

        if outcome_matches(outcome, RECOVERY_OUTCOMES):
            fallback_cid, fallback_outcome = recover_repository_after_loss(
                base_url, headers, repository, ordered, args, state
            )
            cid = fallback_cid or cid
            # Pid\u00e4 molemmat n\u00e4kyviss\u00e4: "stalled->sandbox-replaced" kertoo
            # ett\u00e4 agentti ei vastannut nudgeihin ja conversation korvattiin.
            outcome = f"{outcome}->{fallback_outcome}"

        results.append((repository, cid, outcome))
        durations[repository] = round(time.monotonic() - started, 3)
        api_calls[repository] = API_CALLS - calls_started
        if args.once and not dry_run:
            update_retry_streak(retry_streaks, cid, outcome)
        print()

    if args.once and not dry_run:
        if state_error:
            results.append(("", "", "state-error"))
        results = escalate_stuck_retries(results, retry_streaks, retry_alert_after)
        prune_retry_streaks(retry_streaks, results, fleet_complete)
        prune_resume_times(
            state["last_resume"],
            results,
            fleet_complete,
            state.get("resume_keep"),
        )
        save_error = save_state(state_file, retry_streaks, state["last_resume"])
        if save_error and not state_error:
            results.append(("", "", "state-error"))

    if args.once:
        results = emit_once_outputs(
            results, args, discovery_complete,
            len(excluded_repositories), len(excluded_probe_ids),
            durations=durations, api_calls=api_calls,
        )
        print("--- Yhteenveto ---")
        for repository, cid, outcome in results:
            print(
                f"  {label_repository(repository)}: "
                f"{label_conversation(cid) if cid else '-'} -> {outcome}"
            )
        attention = [
            row for row in results if final_outcome(row[2]) in NEEDS_HUMAN_OUTCOMES
        ]
        if attention and args.fail_on_attention:
            print(
                f"  {len(attention)} repositoriota tarvitsee ihmisen -> "
                "fail-on-attention p\u00e4\u00e4ll\u00e4, palautetaan virhe.",
                file=sys.stderr,
            )
            sys.exit(3)
        at_risk = [
            row for row in results if final_outcome(row[2]) in AT_RISK_OUTCOMES
        ]
        if at_risk and args.fail_on_risk:
            print(
                f"  {len(at_risk)} kohdetta jäi riskitilaan -> "
                "keepalive-ajo epäonnistuu, jotta valvonta hälyttää.",
                file=sys.stderr,
            )
            sys.exit(4)
        return

    continuous_terminal = set(TERMINAL_OUTCOMES) - {"sandbox-replaced"}
    active = {
        cid: repository
        for repository, cid, outcome in results
        if cid and final_outcome(outcome) not in continuous_terminal
    }
    while active:
        # Continuous local mode keeps the already-selected canonical/fallback
        # conversations alive. It never re-discovers a second conversation for
        # the same repository during the same run.
        for cid, repository in list(active.items()):
            outcome = check_conversation(base_url, headers, cid, args, state)
            print(
                f"  {label_repository(repository)}: "
                f"{label_conversation(cid)} -> {outcome}"
            )
            if outcome_matches(outcome, RECOVERY_OUTCOMES):
                candidates = groups.get(
                    normalize_repository_name(repository), []
                )
                canonical = next(
                    (
                        candidate for candidate in candidates
                        if (candidate.get("id") or "").strip() == cid
                    ),
                    {"id": cid},
                )
                new_cid, recovery = recover_repository_after_loss(
                    base_url,
                    headers,
                    repository,
                    order_candidates(canonical, candidates),
                    args,
                    state,
                )
                print(
                    f"  {label_repository(repository)}: "
                    f"{label_conversation(cid)} -> {recovery}"
                )
                if new_cid:
                    active.pop(cid, None)
                    active[new_cid] = repository
                elif recovery not in IN_PROGRESS_OUTCOMES:
                    active.pop(cid, None)
                continue
            # Sama terminaalilogiikka kuin --once-ajossa: my\u00f6s stalled ja
            # budget-exhausted poistuvat seurannasta sen sijaan ett\u00e4 niit\u00e4
            # t\u00f6n\u00e4ist\u00e4isiin loputtomiin.
            if final_outcome(outcome) in continuous_terminal:
                active.pop(cid, None)
        if not active:
            break
        time.sleep(args.interval)




if __name__ == "__main__":
    main()
