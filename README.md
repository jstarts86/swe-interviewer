# swe-interviewer

A mock software engineering interviewer for your own computer. Your coding agent opens a page with an editor, a clock, hidden tests and
an interviewer who pushes back. Afterwards you get a verdict with evidence from what you wrote, tutoring on what you missed, and the model
answer. The built-in problems are set in trading systems and aimed at senior engineers.

![A live coding round](docs/live.png)

## Install

You need Python 3.11 or newer, and either Claude Code, Codex or Antigravity (signed in, no API key), or an **OpenCode Go** subscription key.

```
git clone https://github.com/jsong302/swe-interviewer
cd swe-interviewer
python3 install.py
```

### Using OpenCode Go

Set `OPENCODE_API_KEY` (from `opencode.ai/auth`) and start with `--agent opencode-go` (optionally `--model <model-id>`), or click **OpenCode Go** in the top bar of the page to paste your key and choose a Go model. Saved settings are kept locally in `~/.swe-interviewer/opencode_go.json`.

```
OPENCODE_API_KEY=your-key python3 run.py start --agent opencode-go
```

### Using local or Tailscale models

Any OpenAI-compatible server on this computer, your LAN, or Tailscale (Ollama, LM Studio, llama.cpp, vLLM, etc.) works via `--agent local` or the **Local / Tailscale** button in the top bar. Connections to `localhost`, LAN IPs, `.ts.net` and Tailscale `100.64.0.0/10` addresses automatically bypass system HTTP proxies, and transient HTTP/network failures retry quickly with backoff.

```
SWEI_LOCAL_URL=http://127.0.0.1:11434/v1 python3 run.py start --agent local
SWEI_LOCAL_URL=http://gpu-box.tailnet.ts.net:8000/v1 python3 run.py start --agent local --model qwen2.5-coder
```

On Windows, type `py` wherever this page says `python3`.

Then ask your agent for a mock interview, or start it yourself with `python3 run.py`. `git pull` updates it.
If you move the folder, run `install.py` again. `python3 install.py --remove` takes it out of your agents, and removes the Mac app.

### Mac app

```
python3 install.py --app
```

This builds a small app on your Mac and puts it in Applications. It shows the same page in a window of its own, with the same saved
sessions, and your agent opens it in place of the browser. It needs Apple's free command line tools (`xcode-select --install`). For one
time in the browser, use `python3 run.py start --browser`. If the window's title says that the app is out of date, run
`python3 install.py` again, then quit the app and open it again.

| Language | What it needs | macOS | Windows | Debian, Ubuntu |
|---|---|---|---|---|
| Python | 3.11 or newer | `brew install python` | `winget install Python.Python.3.13` | `sudo apt install python3` |
| Java | a JDK, 17 or newer | `brew install --cask temurin` | `winget install EclipseAdoptium.Temurin.21.JDK` | `sudo apt install default-jdk` |
| C++ | `g++` or `clang++` with C++20 | `xcode-select --install` | `winget install BrechtSanders.WinLibs.POSIX.UCRT` | `sudo apt install g++` |

Python alone is enough for the built-in problems. New questions, whether written, found or pasted, also need Java or C++, because each is
tested in two languages.

`python3 run.py doctor` says what is ready and what is missing, and checks that your agent is signed in. After installing a tool, open a
new terminal, run `python3 run.py stop` and start again, so that the page finds it.

## The rounds

| Round | Minutes | What happens |
|---|---|---|
| Live coding | 45 | One problem in three stages, each changing the last, with an interviewer |
| Timed online test | 75 | Two problems and a clock. Hidden test results come at the end. |
| Debug and code review | 30 | Fix a bug, then review a colleague's change that has problems planted in it |
| System design | 45 | A conversation and a page of notes |
| AI-assisted coding | 60 | Three tasks in a small codebase, with an assistant that sees only what you share |

There are six problems for each round. In the coding rounds you choose Java, Python or C++. The editor has colours and indentation and,
on purpose, nothing else. Hints come only when you ask, and they count.

You can also have your agent **write a new problem**, **search** public pages for questions by company or topic, or **paste your own**.
All of these are turned into a full problem and tested first: solutions in two languages must agree, wrong and slow answers must fail,
and a separate attempt must solve it from the wording alone. For system design and code review, much of that cannot be tested by code,
so those are marked "Not fully checked".

## How the verdict is made

Hidden tests and fixed rules decide what they can. Your agent judges the rest, such as how you explained yourself. Each
of its ratings, and each point it credits you with, must quote something you wrote. One whose quote is not in your own words is removed. The verdict is our own estimate. Firms do not
publish how they score.

## Without an AI

The built-in problems, hidden tests, hints and model answers work with no agent and no internet. The interviewer then uses questions
written in advance and cannot react to what you say. In system design you look up the answers to your questions, and in the AI-assisted
round you do the three tasks by hand. The timed test still gives a verdict. In every round you compare your work with the model answer and
tick a checklist yourself, and you can ask for the AI's review later.

## What leaves your computer

- The page and its server run on your computer and answer only to it. Sessions, pasted questions and generated problems are kept in
  `~/.swe-interviewer/`. To forget them, run `python3 run.py stop` and delete that folder.
- Your messages, code and pasted questions go to the company behind your agent, as in any session with it. Its usage limits apply.
- The interviewer runs with your agent's tools switched off, in an empty folder. If a reply still used a tool, it is thrown away.
- Your code and generated code run as ordinary programs with a time limit. Generated code is filtered first and may not touch files,
  the network or other programs. This is a filter, not a sandbox.

## Working on it

```
python3 -m pytest                        # the app (needs pytest)
python3 tests/browser.py live            # one round in a real browser (needs playwright)
python3 run.py check problems/ID         # prove that a problem is sound
```

[docs/PROBLEMS.md](docs/PROBLEMS.md) explains how to write a problem. Reading `problems/` spoils it for you.

## Credit

- The rating of an AI-assisted round builds on the rubric in
  [ai-coding-interview-practice](https://github.com/azizu06/ai-coding-interview-practice) (MIT).
- Rating how you test your own work follows the
  [Tech Interview Handbook](https://github.com/yangshun/tech-interview-handbook) (MIT).
- The tutoring follows the idea of Jane Street's
  [socratic-tutor](https://github.com/janestreet/agent_skills/blob/master/socratic-tutor/SKILL.md) skill.
- The editor is [CodeMirror](https://codemirror.net) (MIT) and the typeface is [Geist](https://github.com/vercel/geist-font) (OFL 1.1).
  Their licences are in `licenses/`.

To go further, [The-Quant-Prep](https://github.com/shreejitverma/The-Quant-Prep) has notes on trading systems and on how firms interview.

MIT licence. Not connected to any firm.
