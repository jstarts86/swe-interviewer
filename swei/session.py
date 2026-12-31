"""One interview. This code owns the clock, the stages, the hints and when the interviewer may speak.

The agent is only asked for words. Nothing here waits for it: requests run in threads, and a reply is
shown only if it still fits what the candidate is doing."""

from __future__ import annotations

import difflib
import hashlib
import json
import random
import re
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from . import codefilter, prompts, review, runner, store
from .agents import Agent, AgentError
from .problems import FILES, LANGS, MINUTES, ROUNDS, Problem, ProblemError, diff_files, lang_of

QUIET = 240  # seconds without progress before the interviewer asks something
PAUSE = 4  # seconds without a keystroke that count as not typing
HOLD = 45  # how long an unasked-for question may wait for a pause before it is dropped
LATE = 3  # seconds after the end in which the last keystrokes may still arrive
GAP = 60  # least time between two unasked-for questions about running code


class Refused(Exception):
    """The action does not fit the state of the interview. The message is shown to the user."""


def small_diff(old: str, new: str) -> list[list[str]]:
    """Changed lines with three lines around them, as [mark, text]. A gap is marked "@"."""
    out: list[list[str]] = []
    for x in list(difflib.unified_diff(old.rstrip().splitlines(), new.rstrip().splitlines(), lineterm="", n=3))[2:]:
        out.append(["@", ""] if x.startswith("@@") else [x[:1] or " ", x[1:]])
    return out[1:] if out and out[0][0] == "@" else out


def _mark(code: str | dict[str, str]) -> str:
    """Tells whether a result still belongs to the code on screen."""
    return hashlib.sha256(json.dumps(code, sort_keys=True).encode()).hexdigest()[:16]


class Session:
    def __init__(self, d: dict[str, Any], problems: list[Problem], agent: Agent | None, *, now: Callable[[], float] = time.time) -> None:
        self.d, self.problems, self.agent, self.now = d, problems, agent, now
        if agent is not None:
            agent.set_session(d["id"])
        self.lock = threading.RLock()
        self.tab: str | None = None
        self.changed = threading.Condition(self.lock)
        self.version = 1
        self.keep = True
        self.judging = False  # hidden tests are running
        self.over_at: float | None = None
        self.turn = 0  # increases with everything the candidate does that makes older replies stale
        self.pending: threading.Event | None = None  # cancels the request in flight
        self.pending_kind = ""
        self.helping: threading.Event | None = None  # cancels the assistant's request in flight
        self.held: tuple[str, int, float] | None = None
        self.last_key = self.last_progress = self.last_unasked = now()
        self.running_since: float | None = now() if d["state"] == "live" else None
        self.busy = ""  # what the page is waiting for: run, submit or review
        self.trouble = ""
        self.case_cache: dict[tuple[str, int], list[dict[str, Any]]] = {}

    # Creating -------------------------------------------------------------------------------

    @classmethod
    def start(
        cls,
        round_: str,
        lang: str,
        problems: list[Problem],
        agent: Agent | None,
        minutes: int | None = None,
        *,
        keep: bool = True,
        **kw: Any,
    ) -> Session:
        if round_ not in ROUNDS or lang not in LANGS:
            raise Refused("Choose a round and a language.")
        if any(lang not in p.langs for p in problems):
            raise Refused("That question was not prepared for this language.")
        stem = "broken" if round_ == "review" else None
        given = (
            {}
            if round_ == "design"
            else problems[0].files("repo", lang)
            if round_ == "assist"
            else {p.id: p.source(stem, lang) if stem else p.data["starter"][lang] for p in problems}
        )
        d: dict[str, Any] = {
            "id": store.new_id(), "round": round_, "language": lang, "minutes": minutes or MINUTES[round_], "agent": agent.label if agent else "None",
            "problems": [p.id for p in problems], "tested": not any(p.data.get("untested") for p in problems),
            "state": "live", "started": time.time(), "elapsed": 0.0, "seed": random.randrange(1, 10**6),
            "current": 0, "stage": 0, "part": 1, "chat": [], "given": given, "code": dict(given), "snapshots": [], "own": [], "runs": [], "submits": [],
            "hints": [], "skipped": [], "notes": {k: "" for k in prompts.SECTIONS} if round_ == "design" else {}, "comments": [], "review_sent": False,
            "finals": [], "report": None, "asks": [], "changes": [], "tutor": [], "over": False,
        }  # fmt: skip
        s = cls(d, problems, agent, **kw)
        s.keep = keep
        with s.lock:
            s._opening()
        s.save()
        return s

    @classmethod
    def rehearse(cls, p: Problem) -> None:
        """Builds everything the page and the agent will be shown, so that a malformed file fails now and not mid-interview."""
        for lang in p.langs:
            s = cls.start(p.round, lang, [p], None, keep=False)
            for stage in range(len(p.stages) if p.round == "live" else 1):
                s.d["stage"] = stage
                s._opening()
                s._fallback("message")
                json.dumps([s.view(), prompts.turn({**s.d, "elapsed": 0}, p, "message", [])])
            if p.round == "review":
                s.d["part"] = 2
                json.dumps([s.view(), prompts.turn({**s.d, "elapsed": 0}, p, "message", [])])
            if p.round == "assist":
                prompts.assistant_turn(p, s.d, list(s.d["code"]))
            s.d["report"], s.d["state"] = review.build(s.d, [p], None, []), "done"
            json.dumps([s.view(), s.answers(), prompts.review_request(s.d, [p], [], []), prompts.tutor_turn(s.d, [p], [])])

    # Clock ----------------------------------------------------------------------------------

    def elapsed(self) -> float:
        return self.d["elapsed"] + (self.now() - self.running_since if self.running_since is not None else 0)

    def _pause(self) -> None:
        if self.running_since is not None:
            self.d["elapsed"], self.running_since = self.elapsed(), None

    def _resume(self) -> None:
        if self.running_since is None and self.d["state"] == "live" and not self.d["over"]:
            self.running_since = self.now()

    def tick(self) -> None:
        """Called every second while the interview runs."""
        with self.lock:
            if self.d["state"] != "live":
                return
            if self.held:
                self._release()
            if not self.d["over"] and self.elapsed() >= self.d["minutes"] * 60:
                self._time_up()
                return
            quiet = self.now() - self.last_progress >= QUIET and not self._typing()
            if quiet and self.d["round"] != "test" and not self.pending and not self.held and not self.d["over"] and not self.busy:
                self.last_progress = self.now()
                self._ask("quiet")

    def _time_up(self) -> None:
        self._pause()
        self.d["over"], self.over_at = True, self.now()
        self._cancel()
        self._say("system", "Time is up. Your work is locked.")

    # Small helpers --------------------------------------------------------------------------

    @property
    def problem(self) -> Problem:
        return self.problems[self.d["current"]]

    def _typing(self) -> bool:
        return self.now() - self.last_key < PAUSE

    def save(self) -> None:
        with self.lock:
            if self.keep:
                store.save_session({**self.d, "elapsed": self.elapsed()})

    def _touch(self) -> None:
        with self.lock:
            self.version += 1
            self.save()
            self.changed.notify_all()

    def _say(self, who: str, text: str, kind: str = "") -> None:
        self.d["chat"].append({"who": who, "text": text, "at": round(self.elapsed(), 1), "kind": kind})
        self._touch()

    def _live(self, *, saving: bool = False) -> None:
        if self.d["state"] != "live":
            raise Refused("This interview has ended.")
        if not self.d["over"] and self.elapsed() >= self.d["minutes"] * 60:
            self._time_up()  # the clock's own check runs only once a second
        if self.d["over"] and not (saving and self.over_at is not None and self.now() - self.over_at <= LATE):
            raise Refused("Time is up. Finish to see your debrief.")

    def _progress(self) -> None:
        """The candidate did something, so an older unasked-for question no longer fits."""
        self.turn += 1
        self.last_progress = self.now()
        self.held = None

    def _cancel(self) -> None:
        if self.pending:
            self.pending.set()
        self.pending, self.held = None, None
        self._resume()

    def _drop_unasked(self) -> None:
        """Forget a question nobody asked for. A reply to the candidate's own message still arrives."""
        self.held = None
        if self.pending and self.pending_kind != "message":
            self._cancel()

    def _source(self) -> str | dict[str, str]:
        return dict(self.d["code"]) if self.d["round"] == "assist" else self.d["code"][self.problem.id]

    def _snapshot(self, event: str) -> None:
        p = self.problem
        if self.d["round"] == "assist":
            text = "\n\n".join(f"=== {n} ===\n{t}" for n, t in self.d["code"].items() if t != self.d["given"].get(n))
            self.d["snapshots"] = [
                *self.d["snapshots"][-30:],
                {"at": round(self.elapsed(), 1), "event": event, "stage": 0, "problem": p.id, "code": text},
            ]
            return
        self.d["snapshots"].append(
            {
                "at": round(self.elapsed(), 1),
                "event": event,
                "stage": self.d["stage"],
                "problem": p.id,
                "code": self.d["code"].get(p.id, ""),
            }
        )

    def _opening(self) -> None:
        if self.d["round"] == "test":
            return
        p = self.problem
        if self.d["stage"] and self.d["stage"] - 1 in self.d["skipped"]:  # the usual question would build on an answer they do not have
            self._say(
                "interviewer",
                "Leave the last stage as it is. Read this one: how would you approach it, and what can you keep from your code so far?",
                "opening",
            )
            return
        said = p.data["opening"] if p.round in ("design", "assist") else p.stages[self.d["stage"]]["opening"]
        if p.round == "assist" and self.agent is None:
            said = re.sub(r"^Before you ask the assistant for anything[:,] (.)", lambda m: m[1].upper(), said)
        self._say("interviewer", said, "opening")

    # The interviewer ------------------------------------------------------------------------

    def _ask(self, event: str) -> None:
        """Request the interviewer's next line in the background."""
        if self.d["round"] == "test" or self.pending and self.pending_kind == "message" and event in ("run", "submit", "quiet"):
            return
        self._cancel()
        if self.agent is None:
            self._fallback(event)
            return
        cancel = threading.Event()
        self.pending, self.pending_kind = cancel, event
        if self.d["round"] == "design" and event == "message":
            self._pause()  # here the candidate has nothing to do but wait
        due = [m["topic"] for m in store.due(self.d["round"])[:3]]
        with self.lock:
            snap = {**self.d, "elapsed": self.elapsed()}
            text = prompts.turn(snap, self.problem, event, due)
        threading.Thread(target=self._fetch, args=(event, text, self.turn, self._where(), cancel), daemon=True).start()
        self._touch()

    def _where(self) -> tuple[int, int, int]:
        return self.d["current"], self.d["stage"], self.d["part"]

    def _fetch(self, event: str, text: str, turn: int, where: tuple[int, int, int], cancel: threading.Event) -> None:
        said, trouble = "", ""
        try:
            for extra in ("", "\n\nYour last reply contained code, which is not allowed. Ask it in words only."):
                said = self.agent.ask(prompts.INTERVIEWER, text + extra, timeout=90, cancel=cancel).text  # type: ignore[union-attr]
                if not prompts.has_code(said):
                    break
                said = ""
        except AgentError as e:
            trouble = str(e)
        except Exception as e:  # a broken adapter must not leave the page waiting
            trouble = f"The agent failed: {type(e).__name__}"
        with self.lock:
            if self.pending is not cancel:
                return
            self.pending = None
            self._resume()
            self.trouble = trouble
            # An answer to the candidate still fits after a run, but not once the interview has moved on.
            if self.d["state"] != "live" or (where != self._where() if event == "message" else turn != self.turn):
                self._touch()
                return
            if not said:
                self._fallback(event)
            elif said.strip().strip(".").upper() == "PASS":
                self._touch()
            elif event == "message":
                self._say("interviewer", said)
            else:
                self.held = (said, turn, self.now())
                self._release()
                self._touch()

    def _release(self) -> None:
        """Show an unasked-for question once typing pauses, or drop it."""
        assert self.held
        said, turn, since = self.held
        if turn != self.turn or self.now() - since > HOLD:
            self.held = None
        elif not self._typing():
            self.held, self.last_unasked = None, self.now()
            self.last_progress = self.now()
            self._say("interviewer", said)

    def _fallback(self, event: str) -> None:
        """The agent could not answer. Use a prepared follow-up so the interview goes on."""
        if event in ("run", "accepted"):
            self._touch()
            return
        p = self.problem
        asked = {m["text"] for m in self.d["chat"]}
        if self.agent is None and p.round == "assist":  # nor is there an assistant to ask about
            asked |= {x for x in p.data["probes"] if prompts.ABOUT_ASSISTANT.search(x)}
        pool = (
            [x["ask"] for x in p.data["probes"]]
            if p.round == "design"
            else list(p.data["probes"])
            if p.round == "assist"
            else p.stages[self.d["stage"]].get("probes", [])
            if self.d["part"] == 1
            else []
        )
        general = ["What did you assume there, and what happens if it does not hold?", "Which case worries you most right now?", "Go on."]
        self._say("interviewer", next((x for x in [*pool, *general] if x not in asked), "Go on."), "prepared")

    # What the candidate can do --------------------------------------------------------------

    def act(self, a: dict[str, Any]) -> None:
        fn = getattr(self, f"do_{a.get('type')}", None)
        if fn is None:
            raise Refused("Unknown action.")
        with self.lock:  # so that no other tab can take over in between
            if self.d["state"] == "live" and self.tab and a.get("tab") not in (None, self.tab) and a["type"] != "here":
                raise Refused("This interview is open in another tab.")
            fn(a)

    def do_here(self, a: dict[str, Any]) -> None:
        """The tab that was opened last is the one that writes. Two would overwrite each other's code."""
        with self.lock:
            if self.tab != a.get("tab"):
                self.tab = a.get("tab")
                self._touch()

    def do_typing(self, a: dict[str, Any]) -> None:
        with self.lock:
            self.last_key = self.now()

    def do_code(self, a: dict[str, Any]) -> None:
        with self.lock:
            self._live(saving=True)
            if a.get("problem") not in self.d["code"] or self.d["part"] != 1:
                raise Refused("There is no code to save here.")
            text = str(a.get("text", ""))
            if len(text) > 200_000:
                raise Refused("This file is too long to save. The last version that fits is kept.")
            if text != self.d["code"][a["problem"]]:
                self.d["code"][a["problem"]] = text
                self.save()

    def do_notes(self, a: dict[str, Any]) -> None:
        with self.lock:
            self._live(saving=True)
            if a.get("section") not in self.d["notes"]:
                raise Refused("Unknown section.")
            self.d["notes"][a["section"]] = str(a.get("text", ""))[:20_000]
            self.save()

    def do_message(self, a: dict[str, Any]) -> None:
        with self.lock:
            text = str(a.get("text", "")).strip()[:8000]
            self._live()
            if not text or self.d["round"] == "test":
                return
            self._progress()
            self.last_key = 0
            self._say("you", text)
            self._ask("message")

    def do_hint(self, a: dict[str, Any]) -> None:
        with self.lock:
            self._live()
            p, stage = self.problem, self.d["stage"]
            if p.round == "test" or self.d["part"] == 2:
                raise Refused("There are no hints here.")
            hints = p.data["hints"] if p.round in ("design", "assist") else p.stages[stage]["hints"]
            used = sum(h["stage"] == stage for h in self.d["hints"])
            if used >= len(hints):
                raise Refused("There are no more hints for this part.")
            self._progress()
            self._drop_unasked()
            self.d["hints"].append({"stage": stage, "at": round(self.elapsed(), 1), "text": hints[used]})
            self._say("system", f"You asked for a hint ({used + 1} of {len(hints)})")
            self._say("interviewer", hints[used], "hint")

    def do_problem(self, a: dict[str, Any]) -> None:
        with self.lock:  # also after the time is up, to look
            if self.d["state"] != "live":
                raise Refused("This interview has ended.")
            if self.d["round"] != "test" or a.get("index") not in range(len(self.problems)):
                raise Refused("That problem does not exist.")
            self.d["current"] = a["index"]
            self._touch()

    def _begin(self, what: str) -> tuple[Problem, int, str | dict[str, str]]:
        self._live()
        if self.busy:
            raise Refused("Your last run has not finished yet.")
        if self.d["round"] == "design" or self.d["part"] == 2:
            raise Refused("There is no code to run here.")
        self.busy = what
        self._progress()
        self._drop_unasked()
        self._snapshot(what)
        self._touch()
        return self.problem, self.d["stage"], self._source()

    def _judge(self, p: Problem, stage: int, code: str | dict[str, str], cases: list[dict[str, Any]]) -> runner.Judged:
        lang = self.d["language"]
        return runner.judge(lang, code, p.data["entry"], cases, tol=p.tol, limit_ms=p.limit_ms(lang))

    def cases(self, p: Problem, stage: int) -> list[dict[str, Any]]:
        key = (p.id, stage)
        if key not in self.case_cache:
            self.case_cache[key] = p.cases(stage, seed=self.d["seed"])
        return self.case_cache[key]

    def do_run(self, a: dict[str, Any]) -> None:
        with self.lock:
            p, stage, code = self._begin("run")
        threading.Thread(target=self._run, args=(p, stage, code), daemon=True).start()

    def _run(self, p: Problem, stage: int, code: str | dict[str, str]) -> None:
        rows, fatal = [], None
        shown = [c for x in p.stages for c in x["examples"]] if p.round == "assist" else p.stages[stage]["examples"]
        try:
            j = self._judge(p, stage, code, shown)
            fatal = j.fatal
            for i, r in enumerate(j.cases):
                call, want, got = (
                    prompts.first_wrong(shown[i], r["got"], self.d["language"]) if not r["ok"] else ("", r["expected"], r["got"])
                )
                rows.append(
                    {
                        "call": call,
                        "name": shown[i].get("name") or f"Example {i + 1}",
                        "ok": r["ok"],
                        "got": got,
                        "expected": want,
                        "error": r["error"],
                        "stdout": r["stdout"],
                    }
                )
        except Exception as e:
            fatal = f"The program could not run your code: {e}"
        with self.lock:
            self.busy = ""
            self.d["runs"] = [
                *self.d["runs"][-40:],
                {"problem": p.id, "stage": stage, "code": _mark(code), "rows": rows, "fatal": fatal, "at": round(self.elapsed(), 1)},
            ]
            good, what = sum(r["ok"] for r in rows), "visible tests" if p.round == "assist" else "examples"
            self._say(
                "system",
                f"You ran the {what}: your code did not run" if fatal else f"You ran the {what}: {good} of {len(shown)} passed",
            )
            if not fatal and self.now() - self.last_unasked > GAP and self.d["state"] == "live" and not self.d["over"]:
                self._ask("run")

    def do_try(self, a: dict[str, Any]) -> None:
        """Run the candidate's own input. There is no expected answer: checking it is their job."""
        text = str(a.get("text", "")).strip()[:4000]
        with self.lock:
            self._live()
            try:
                case = prompts.read_case(self.problem.data["entry"], text, self.d["language"])
            except (ValueError, KeyError) as e:
                raise Refused(str(e)) from None
            p, stage, code = self._begin("run")
        threading.Thread(target=self._try, args=(p, code, text, case), daemon=True).start()

    def _try(self, p: Problem, code: str | dict[str, str], text: str, case: dict[str, Any]) -> None:
        shown, error, stdout = "", "", ""
        # The box starts with an example. Running that as it is shows nothing about the candidate.
        examples = [c for s in p.stages for c in s["examples"]]
        typed = "" if any(all(c[k] == case[k] for k in case) for c in examples) else text
        try:
            out = runner.run_solution(self.d["language"], code, p.data["entry"], [case], 10)
            r = out.results[0] if out.results else {}
            error = (
                out.fatal
                or r.get("error")
                or ("" if "got" in r else "Ran out of time." if out.timed_out else "Your program stopped early.")
            )
            stdout = r.get("stdout", "")
            if not error:
                shown = prompts.show_case(p.data["entry"], {**case, "expected": r["got"]}, self.d["language"], p.answering)
        except Exception as e:
            error = f"The program could not run your code: {e}"
        with self.lock:
            self.busy = ""
            self.d["own"].append(
                {
                    "problem": p.id,
                    "at": round(self.elapsed(), 1),
                    "text": text,
                    "code": _mark(code),
                    "typed": typed,
                    "result": shown,
                    "error": error,
                    "stdout": stdout,
                }
            )
            if self.d["round"] == "test":
                self._touch()
            else:
                self._say("system", "You tried your own input")

    def do_submit(self, a: dict[str, Any]) -> None:
        with self.lock:
            p, stage, code = self._begin("submit")
            self.judging = True
        work = (self._submit_tasks, (p, code)) if p.round == "assist" else (self._submit, (p, stage, code))
        threading.Thread(target=work[0], args=work[1], daemon=True).start()

    def _result(self, p: Problem, stage: int, code: str | dict[str, str]) -> dict[str, Any]:
        """Hidden test results. `trouble` means the problem is at fault, not the candidate."""
        if p.data.get("untested"):
            return {"ok": False, "untested": True, "passed": 0, "total": 0, "slow": False, "fatal": None}
        try:
            j = self._judge(p, stage, code, self.cases(p, stage))
        except (ProblemError, OSError) as e:
            return {"ok": False, "passed": 0, "total": 0, "slow": False, "fatal": None, "trouble": str(e)}
        bad = [r for r in j.cases if not r["ok"]]
        # The first failure, kept for the debrief. Small ones are easier to learn from.
        first = min((r for r in bad if not r["large"]), key=lambda r: len(str(r["case"])), default=None)
        fail = first and {"case": {k: v for k, v in first["case"].items() if k != "example"}, "got": first["got"], "error": first["error"]}
        crash = any(r["error"] and not r["late"] for r in bad)
        return {"ok": j.ok, "passed": j.passed, "total": j.total, "slow": j.slow, "fatal": j.fatal, "crash": crash, "fail": fail}

    def _judged(self, p: Problem, stage: int, code: str | dict[str, str]) -> dict[str, Any]:
        """A failure of our own never looks like a result."""
        try:
            return self._result(p, stage, code)
        except Exception as e:
            return {"ok": False, "passed": 0, "total": 0, "slow": False, "fatal": None, "trouble": f"{type(e).__name__}: {e}"}

    def _submit_tasks(self, p: Problem, code: str | dict[str, str]) -> None:
        """The AI-assisted round: every task is judged each time."""
        results = []
        for i in range(len(p.stages)):
            results.append(self._judged(p, i, code))
        with self.lock:
            self.judging = False
            self.changed.notify_all()
            if self.d["state"] != "live":
                return  # the review judges the last version of every task itself
            self.busy = ""
            at = round(self.elapsed(), 1)
            self.d["submits"] += [{"problem": p.id, "stage": i, "at": at, **r} for i, r in enumerate(results)]

            def word(r: dict[str, Any]) -> str:
                return (
                    "passed"
                    if r["ok"]
                    else "not tested"
                    if r.get("untested") or r.get("trouble")
                    else "your code did not run"
                    if r["fatal"]
                    else "too slow"
                    if r["slow"] and r["passed"] == r["total"] - 1
                    else "not passed"
                )

            self._say("system", "You submitted. " + ", ".join(f"Task {i + 1}: {word(r)}" for i, r in enumerate(results)))
            if not self.d["over"]:
                self._ask("finished" if all(r["ok"] for r in results) else "submit")

    def _submit(self, p: Problem, stage: int, code: str | dict[str, str]) -> None:
        r = self._judged(p, stage, code)
        with self.lock:
            self.judging = False
            self.changed.notify_all()
            self.d["submits"].append({"problem": p.id, "stage": stage, "at": round(self.elapsed(), 1), "code": _mark(code), **r})
            if self.d["state"] != "live":
                return  # it still counts: the review waits for it
            self.busy = ""
            if self.d["round"] == "test":
                self._touch()  # results stay hidden until the test is over
                return
            if r.get("trouble"):
                self._say("system", f"The hidden tests could not run. {r['trouble']} You can move on without losing anything.")
            elif r.get("untested"):
                self._say("system", "This question has no checked tests, so your answer was saved without a result.")
                self._advance()
            elif r["ok"]:
                self._say(
                    "system",
                    f"Stage {stage + 1} passed the hidden tests" if self.d["round"] == "live" else "Fixed: every hidden test passes",
                )
                self._advance()
            else:
                why = (
                    "your code did not run"
                    if r["fatal"]
                    else "too slow on the large input"
                    if r["slow"] and r["passed"] == r["total"] - 1
                    else "some cases crash"
                    if r["crash"]
                    else "some answers are wrong"
                )
                self._say("system", f"You submitted: not passed, {why}")
                if not self.d["over"]:
                    self._ask("submit")

    def do_skip(self, a: dict[str, Any]) -> None:
        with self.lock:
            self._live()
            if self.busy or self.d["round"] not in ("live", "review") or self.d["part"] == 2 or self._finished():
                raise Refused("There is nothing to move on from.")
            self._progress()
            self._drop_unasked()
            self._snapshot("skip")
            self.d["skipped"].append(self.d["stage"])
            self._say(
                "system", f"You moved on from stage {self.d['stage'] + 1}" if self.d["round"] == "live" else "You moved on from the bug"
            )
            self._advance()

    def _finished(self) -> bool:
        return self.d["stage"] >= len(self.problem.stages) - 1 and self._done(self.d["stage"])

    def _done(self, stage: int) -> bool:
        return stage in self.d["skipped"] or any(s["stage"] == stage and (s["ok"] or s.get("untested")) for s in self.d["submits"])

    def _advance(self) -> None:
        self.turn += 1
        if self.d["round"] == "review":
            self.d["part"] = 2
            self._say(
                "interviewer",
                "Now the change on the left. A colleague wants to merge it today. Comment on the lines you would stop it for, most serious first. What do you check before anything else?",
                "opening",
            )
        elif self.d["stage"] < len(self.problem.stages) - 1:
            self.d["stage"] += 1
            self._opening()
        elif not self.d["over"]:
            self._ask("finished")

    def do_comment(self, a: dict[str, Any]) -> None:
        with self.lock:
            self._live()
            text, line = str(a.get("text", "")).strip()[:4000], a.get("line")
            lines = self.problem.data["review"]["diff"][self.d["language"]] if self.d["round"] == "review" and self.d["part"] == 2 else []
            if self.d["review_sent"] or not text or not isinstance(line, int) or not 1 <= line <= len(lines):
                raise Refused("That comment cannot be added.")
            self._progress()
            sev = a.get("severity") if a.get("severity") in ("must", "should") else "should"
            self.d["comments"].append({"id": store.new_id(), "line": line, "text": text, "severity": sev, "at": round(self.elapsed(), 1)})
            self._touch()

    def do_uncomment(self, a: dict[str, Any]) -> None:
        with self.lock:
            self._live()
            if self.d["review_sent"]:
                raise Refused("Your review has been submitted.")
            self.d["comments"] = [c for c in self.d["comments"] if c["id"] != a.get("id")]
            self._touch()

    def do_send_review(self, a: dict[str, Any]) -> None:
        with self.lock:
            self._live()
            if self.d["part"] != 2 or self.d["review_sent"]:
                raise Refused("There is no review to submit.")
            self._progress()
            self.d["review_sent"] = True
            n = len(self.d["comments"])
            self._say("system", f"You submitted your review with {n} comment{'s' * (n != 1)}")
            self._ask("review_done")

    # The AI-assisted round ------------------------------------------------------------------

    def do_ask(self, a: dict[str, Any]) -> None:
        """A request to the candidate's assistant. It gets the files they share, and nothing else."""
        with self.lock:
            self._live()
            text = str(a.get("text", "")).strip()[:8000]
            if self.d["round"] != "assist" or not text:
                raise Refused("There is no assistant in this round.")
            if self.agent is None:
                raise Refused("No agent is signed in, so there is no assistant.")
            if self.helping:
                raise Refused("The assistant is still answering. Wait, or stop it.")
            wanted = a.get("shared") if isinstance(a.get("shared"), list) else []
            shared = [n for n in ["README.md", *self.d["code"]] if n in wanted]
            self._progress()
            self._drop_unasked()
            self.d["asks"].append({"who": "you", "text": text, "shared": shared, "at": round(self.elapsed(), 1)})
            request = prompts.assistant_turn(self.problem, self.d, shared)
            base = {n: self.d["code"][n] for n in shared if n in self.d["code"]}
            self.helping = threading.Event()
            self._touch()
            threading.Thread(target=self._help, args=(request, base, self.helping), daemon=True).start()

    def do_stop_assistant(self, a: dict[str, Any]) -> None:
        with self.lock:
            if self.helping:
                self.helping.set()

    def _help(self, request: str, base: dict[str, str], cancel: threading.Event) -> None:
        try:
            said = self.agent.ask(prompts.ASSISTANT, request, effort="medium", timeout=240, cancel=cancel).text  # type: ignore[union-attr]
        except AgentError as e:
            said = "Stopped." if cancel.is_set() else f"The assistant could not answer. {e}"
        except Exception as e:
            said = f"The assistant could not answer: {type(e).__name__}"
        with self.lock:
            self.helping = None
            if self.d["state"] != "live":
                return
            ids: list[str] = []
            refused, notes = [], []
            for name, new in prompts.CHANGE.findall(said):
                fresh = name not in self.d["code"]
                ok = name in base or fresh and lang_of(name) == self.d["language"] and self._new_name(name)
                old = base.get(name, "")
                local = codefilter.own_modules([*self.d["code"], name])
                banned = codefilter.problems_in(name, new, local) if ok else []
                if not ok:
                    refused.append(name)
                elif banned:
                    notes.append(f"Its change to {name} was left out: {banned[0]}, which is not allowed in code it writes.")
                elif new.rstrip() != old.rstrip():
                    cid = store.new_id()
                    self.d["changes"].append(
                        {
                            "id": cid,
                            "file": name,
                            "base": old,
                            "text": new.rstrip() + "\n",
                            "diff": small_diff(old, new),
                            "state": "open",
                            "at": round(self.elapsed(), 1),
                            "took": 0,
                        }
                    )
                    ids.append(cid)
            words = re.sub(r"\n{3,}", "\n\n", prompts.CHANGE.sub("", said)).strip()
            if refused:
                words += f"\n\n(It also tried to write {', '.join(refused)}. That was left out: you have not shared the file, or its name cannot be used.)"
            for note in notes:
                words += f"\n\n({note})"
            self.d["asks"].append({"who": "assistant", "text": words, "changes": ids, "at": round(self.elapsed(), 1)})
            self._touch()

    def _new_name(self, name: str) -> bool:
        taken = {n.lower() for n in self.d["code"]}  # Mac and Windows do not tell a.py from A.py
        return runner.usable(name) and name.lower() not in taken and name.partition(".")[0] not in sys.stdlib_module_names

    def do_decide(self, a: dict[str, Any]) -> None:
        with self.lock:
            self._live()
            c = next((c for c in self.d["changes"] if c["id"] == a.get("id") and c["state"] == "open"), None)
            if not c:
                raise Refused("That change has already been decided.")
            if a.get("accept"):
                if self.d["code"].get(c["file"], "") != c["base"]:
                    raise Refused(f"{c['file']} has changed since this was proposed. Reject it and ask again.")
                self.d["code"][c["file"]] = c["text"]
            self._progress()
            c.update(state="accepted" if a.get("accept") else "rejected", took=round(self.elapsed() - c["at"], 1))
            self._say("system", f"You {c['state']} a change to {c['file']}")
            if a.get("accept") and self.now() - self.last_unasked > GAP:
                self._ask("accepted")

    # Ending ---------------------------------------------------------------------------------

    def do_end(self, a: dict[str, Any]) -> None:
        with self.lock:
            if self.d["state"] != "live":
                return
            self._cancel()
            if self.helping:
                self.helping.set()
            self._pause()
            self.d["state"], self.busy = "reviewing", "review"
            if self.d["round"] != "design" and self.d["part"] == 1:
                self._snapshot("end")
            self._touch()
        threading.Thread(target=self.debrief, daemon=True).start()

    def do_retry_review(self, a: dict[str, Any]) -> None:
        with self.lock:
            if self.d["state"] != "done" or not self.trouble and (self.d["report"] or {}).get("judged", True):
                raise Refused("The review is already complete.")
            if self.agent is None:
                raise Refused("No agent is available yet.")
            self.d["state"], self.busy, self.trouble = "reviewing", "review", ""
            self._touch()
        threading.Thread(target=self.debrief, daemon=True).start()

    def do_self_review(self, a: dict[str, Any]) -> None:
        """Without an agent, the candidate ticks the same points. What is left open comes back in later sessions."""
        with self.lock:
            rep = self.d["report"] or {}
            points, issues = rep.get("checklist", []), rep.get("issues", [])
            marks = a.get("marks")
            if self.d["state"] != "done" or rep.get("judged", True):
                raise Refused("There is nothing to review yourself here.")
            if not isinstance(marks, list) or len(marks) != len(points) + len(issues):
                raise Refused("The list has changed. Reload the page.")
            self.d["self"] = [m is True for m in marks]
            if a.get("draft"):  # ticked, and not saved yet
                self.save()
                return
            names = [p["point"] for p in points] + [x["title"] for x in issues]
            open_ = [t for t, m in zip(names, marks) if m is not True]
            topics = sorted({t for p in self.problems for t in p.data.get("topics", [])})
            done = {t.casefold() for t in names if t not in open_}  # also when an older session left it open
            store.record_misses(
                self.d["id"], self.d["round"], topics, open_, [m["id"] for m in store.due(self.d["round"]) if m["topic"].casefold() in done]
            )
            self._touch()

    def _finals(self) -> list[dict[str, Any]]:
        """The result that counts for each stage or problem. A pass during the interview stands;
        otherwise the last version of the code is judged now, and the better of that and their best submission counts."""
        out = []
        for i, p in enumerate(self.problems):
            for stage in range(len(p.stages)):
                label = (
                    p.data["title"]
                    if self.d["round"] == "test"
                    else f"Stage {stage + 1}"
                    if self.d["round"] == "live"
                    else f"Task {stage + 1}"
                    if self.d["round"] == "assist"
                    else "The bug"
                )
                mine = [s for s in self.d["submits"] if s["problem"] == p.id and s["stage"] == stage]
                hit = next((s for s in mine if s["ok"]), None) if p.round != "assist" else None
                if hit and self.d["round"] == "test" and hit.get("code") != _mark(self.d["code"][p.id]):
                    hit = {**hit, "earlier": True}
                if (
                    hit is None
                    and stage <= (self.d["stage"] if i == self.d["current"] or self.d["round"] == "test" else 0)
                    or hit is None
                    and self.d["round"] == "assist"
                ):
                    hit = self._judged(p, stage, dict(self.d["code"]) if p.round == "assist" else self.d["code"][p.id])
                    if p.round != "assist" and mine:  # what they typed after their best submission cannot make it worse
                        best = max(mine, key=lambda s: s["passed"])
                        hit = {**best, "earlier": True} if best["passed"] > hit["passed"] and not hit["ok"] else hit
                out.append(
                    {
                        "label": label,
                        "problem": p.id,
                        "stage": stage,
                        **(hit or {"ok": False, "passed": 0, "total": 0, "slow": False, "fatal": None, "reached": False}),
                    }
                )
        return out

    def debrief(self) -> None:
        trouble, rep = "", None
        due = store.due(self.d["round"])
        with self.changed:
            self.changed.wait_for(lambda: not self.judging, 300)
        try:
            if not self.d["finals"] and self.d["round"] != "design":
                finals = self._finals()
                with self.lock:
                    self.d["finals"] = finals
                    if any(f.get("trouble") for f in finals):
                        self.d["tested"] = False
            rep = review.build(self.d, self.problems, self.agent, due)
        except AgentError as e:
            trouble = str(e)
        except Exception as e:
            trouble = f"The review failed: {type(e).__name__}: {e}"
        if rep is None:  # the test results never depend on the agent
            try:
                rep = review.build(self.d, self.problems, None, due)
            except Exception as e:  # a damaged problem must not leave the page waiting
                rep, trouble = {**review.NOTHING}, trouble or f"The review failed: {type(e).__name__}"
        with self.lock:
            if rep["judged"]:  # otherwise what the candidate ticked stays
                self.d["self"] = None
                topics = sorted({t for p in self.problems for t in p.data.get("topics", [])})
                store.record_misses(self.d["id"], self.d["round"], topics, [m["topic"] for m in rep["misses"]], rep["fixed"])
            self.d["report"], self.d["state"], self.busy, self.trouble = rep, "done", "", trouble
            self._touch()
        if self.agent and not trouble and rep["judged"] and not self.d["tutor"]:
            self._tutor()

    # Tutoring -------------------------------------------------------------------------------

    def do_tutor(self, a: dict[str, Any]) -> None:
        with self.lock:
            text = str(a.get("text", "")).strip()[:8000]
            if self.d["state"] != "done" or not text or self.agent is None:
                raise Refused("Tutoring starts after the review.")
            if self.pending:
                self.pending.set()
            self.d["tutor"].append({"who": "you", "text": text})
            self._touch()
        threading.Thread(target=self._tutor, daemon=True).start()

    def _tutor(self) -> None:
        cancel = threading.Event()
        with self.lock:
            self.pending, self.pending_kind = cancel, "tutor"
            text = prompts.tutor_turn(self.d, self.problems, review.result_lines(self.d))
            self._touch()
        said, trouble = "", ""
        try:
            said = self.agent.ask(prompts.TUTOR, text, timeout=180, cancel=cancel).text  # type: ignore[union-attr]
        except AgentError as e:
            trouble = str(e)
        with self.lock:
            if self.pending is not cancel:
                return
            self.pending, self.trouble = None, trouble
            if said:
                self.d["tutor"].append({"who": "interviewer", "text": said})
            self._touch()

    # What the page may see ------------------------------------------------------------------

    def view(self) -> dict[str, Any]:
        """Never includes hints not yet asked for, follow-ups, checklists, or anything about the solution."""
        with self.lock:
            d, lang = self.d, self.d["language"]
            live = d["state"] == "live"
            out: dict[str, Any] = {
                "version": self.version, "id": d["id"], "round": d["round"], "roundName": ROUNDS[d["round"]], "language": lang, "minutes": d["minutes"],
                "state": d["state"], "over": d["over"], "left": max(0, d["minutes"] * 60 - self.elapsed()), "ticking": self.running_since is not None,
                "chat": d["chat"], "hintsUsed": len(d["hints"]), "busy": self.busy, "trouble": self.trouble, "agent": d["agent"], "alone": self.agent is None, "tested": d["tested"],
                "replying": self.pending is not None and self.pending_kind in ("message", "tutor", "finished", "review_done"), "current": d["current"], "stage": d["stage"], "part": d["part"],
                "tab": self.tab, "skipped": d["skipped"], "notes": d["notes"], "comments": d["comments"], "reviewSent": d["review_sent"], "problems": [],
            }  # fmt: skip
            for i, p in enumerate(self.problems):
                item: dict[str, Any] = {"id": p.id, "title": p.data["title"], "label": p.data.get("label", "")}
                if p.round == "design":
                    item["prompt"] = p.data["prompt"]
                    if self.agent is None:  # nobody can answer, so the candidate looks an answer up
                        item["facts"] = [{"ask": f["ask"], "answer": f["answer"]} for f in p.data["facts"]]
                else:
                    upto = len(p.stages) - 1 if p.round == "assist" else d["stage"] if d["round"] != "test" else 0
                    item["stages"] = [
                        {
                            "title": s["title"],
                            "prompt": p.local(s["prompt"], lang),
                            "signature": s.get("signatures", {}).get(lang, ""),
                            "examples": [prompts.show_case(p.data["entry"], c, lang, p.answering) for c in s["examples"]],
                        }
                        for s in p.stages[: upto + 1]
                    ]
                    item["code"] = d["code"].get(p.id, "")
                    item["file"] = f"{p.data['entry']['java_class']}.java" if lang == "java" else f"solution.{FILES[lang][-1]}"
                    item["submitted"] = any(s["problem"] == p.id for s in d["submits"])
                    item["run"] = next(
                        (r for r in reversed(d["runs"]) if r["problem"] == p.id and r["stage"] == (d["stage"] if i == d["current"] else 0)),
                        None,
                    )
                    if p.round == "assist":
                        item["file"] = p.entry_file(lang)
                        item["readme"], item["files"], item["given"] = p.local(p.text("repo/README.md"), lang), d["code"], list(d["given"])
                        out["asks"] = d["asks"]
                        out["changes"] = {
                            c["id"]: {k: c[k] for k in ("id", "file", "diff", "state")} | {"isNew": not c["base"]} for c in d["changes"]
                        }
                        out["passed"] = [s["ok"] for s in d["submits"][-len(p.stages) :]]
                        out["helping"] = self.helping is not None
                    item["own"] = next((o for o in reversed(d["own"]) if o["problem"] == p.id), None)
                    now = _mark(d["code"] if p.round == "assist" else d["code"][p.id])
                    for k in ("run", "own"):
                        if item[k]:
                            item[k] = {**item[k], "stale": item[k].get("code") != now}
                if p.round == "review" and d["part"] == 2:
                    r = p.data["review"]
                    item["review"] = {
                        "title": r["title"],
                        "context": p.local(r["context"], lang),
                        "file": r["file"][lang],
                        "diff": r["diff"][lang],
                    }
                out["problems"].append(item)
            out["stages"] = len(self.problem.stages)
            out["finished"] = d["round"] in ("live", "review") and self._finished()
            if not live:
                out["report"], out["tutor"], out["self"] = d["report"], d["tutor"], d.get("self")
                out["unreached"] = prompts.unreached(d, self.problems)
                out["canReview"] = self.agent is not None and not (d["report"] or {}).get("judged", True)
                out["finals"] = (
                    [
                        {
                            k: f.get(k)
                            for k in ("label", "ok", "passed", "total", "slow", "fatal", "untested", "trouble", "reached", "earlier")
                        }
                        | (
                            {
                                "fail": prompts.show_case(
                                    (q := self._problem(f["problem"])).data["entry"], f["fail"]["case"], lang, q.answering
                                ),
                                "got": f["fail"]["got"],
                                "error": f["fail"]["error"],
                            }
                            if f.get("fail")
                            else {}
                        )
                        for f in d["finals"]
                    ]
                    if d["state"] == "done"
                    else []
                )
            return out

    def _problem(self, pid: str) -> Problem:
        return next(p for p in self.problems if p.id == pid)

    def _counted(self, p: Problem) -> str:
        """The code behind the result: the last version, or the earlier submission that did better."""
        best = next((f.get("code") for f in self.d["finals"] if f["problem"] == p.id and f.get("earlier")), None)
        return next((x["code"] for x in self.d["snapshots"] if best and _mark(x["code"]) == best), self.d["code"][p.id])

    def answers(self) -> list[dict[str, Any]]:
        """The model answers. Refused until the debrief."""
        if self.d["state"] != "done":
            raise Refused("The model answer opens after the interview.")
        lang, out = self.d["language"], []
        for p in self.problems:
            a = {
                "title": p.data["title"],
                "text": p.local(p.text("model.md"), lang),
                "code": p.changes(lang) if p.round == "assist" else p.source("ref", lang) if p.round != "design" else "",
                "verified": not p.data.get("untested"),
                "mine": prompts.notes_text(self.d)
                if p.round == "design"
                else diff_files(self.d["given"], self.d["code"])
                if p.round == "assist"
                else self._counted(p),
            }
            if p.round == "review":
                a["fixed"] = p.source("fixed", lang)
            out.append(a)
        return out

    def wait(self, version: int, timeout: float) -> None:
        with self.changed:
            if self.version == version:
                self.changed.wait(timeout)
