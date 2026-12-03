<img src="https://r2.browser-use.com/github/ajsdlasnnalsgasld.png" alt="Browser Harness" width="100%" />

# Browser Harness ♞

> **This fork** (`jackmparker/browser-harness`, branch `jack/parallel-agents`) lets several agents
> share one browser at the same time without taking focus. Setup and the full picture:
> [agent-dev-setup](https://github.com/jackmparker/agent-dev-setup). What it changes:
>
> - Agents drive a separate **agent Chrome** (profile `~/.chrome-agents`, port 9333), never yours.
>   It runs from a renamed copy of Chrome (`~/Applications/Agent Chrome.app`), so macOS never mixes it up with yours.
>   A call made inside an agent worktree (`.aikit/worktrees/<name>` or `.claude/worktrees/<name>`)
>   gets that worktree's own agent Chrome instead (profile `~/.chrome-agents-checkouts/<name>`,
>   its own port and daemon), started with the staging sign-in copied from the main one. A page
>   that hangs or crashes Chrome then stops only that worktree's agents.
>   `BU_AGENT_CHROME_SHARED=1` forces the main one. The sign-in lives in the main one, so a sign-in
>   check or a sign-in window from inside a worktree needs it.
>   `run.py` starts it when needed, **headless by default**.
>   `browser-harness --agent-chrome headed|headless|status` switches; `headed` opens the staging
>   sign-in page. `browser-harness --agent-chrome restart` stops a hung agent Chrome (force-stop
>   after 10 s) and starts it again.
> - One shared daemon (`BU_NAME=agents`) keeps a current tab per agent session (`BU_CLIENT`, set
>   from the Claude Code session id).
> - `claim_tab()` / `release_tab()` (in `agent-workspace/agent_helpers.py`) give each session its
>   own labelled window ("🤖 wt1 4f2a ·"), with focus emulation, and block the macOS file picker
>   (use `upload_file()`). A call that turned request interception (CDP `Fetch`) on ends by
>   failing every paused request and moving the page to `about:blank`, then turns interception
>   off: on a live page, turning it off sends the paused and later requests to the server for
>   real. Paused-request events are never dropped from the event buffer (5,000 events). Never call
>   `DOM.getDocument` with `depth=-1` on a page that keeps changing: it hangs the agent Chrome
>   (it grows about 30 MB per second until it dies). `upload_file()` uses `depth=1`.
> - Chrome runs with renderer accessibility off, keeps its last 5 logs
>   (`~/.chrome-agents/chrome_debug-*.log`), and the daemon log (`/tmp/bu-agents.log`) appends
>   with times.

Connect an LLM directly to your real browser with a thin, editable CDP harness. For browser tasks where you need **complete freedom**.

One websocket to Chrome, nothing between. The agent writes what's missing during execution. The harness improves itself every run.

```
  ● agent: wants to upload a file
  │
  ● agent-workspace/agent_helpers.py → helper missing
  │
  ● agent writes it                         agent_helpers.py
  │                                                       + custom helper
  ✓ file uploaded
```

**You will never use the browser again.**

## Setup prompt

Paste into Claude Code or Codex:

```text
Set up https://github.com/browser-use/browser-harness for me.

Read `install.md` first to install and connect this repo to my real browser. Then read `SKILL.md` for normal usage. Use `agent-workspace/agent_helpers.py` and `agent-workspace/domain-skills/` for task-specific edits. When you open a setup or verification tab, activate it so I can see the active browser tab. After it is installed, open this repository in my browser and, if I am logged in to GitHub, ask me whether you should star it for me as a quick demo that the interaction works — only click the star if I say yes. If I am not logged in, just go to browser-use.com.
```

When this page appears, tick the checkbox so the agent can connect to your browser:

<img src="docs/setup-remote-debugging.png" alt="Remote debugging setup" width="520" style="border-radius: 12px;" />

See [agent-workspace/domain-skills/](agent-workspace/domain-skills/) for example tasks.

## Free remote browsers

Useful for stealth, sub-agents, or deployment.<br>
**Free tier: 3 concurrent browsers, proxies, captcha solving, and more. No card required.**

- Grab a key at [cloud.browser-use.com/new-api-key](https://cloud.browser-use.com/new-api-key)
- Or let the agent sign up itself via [docs.browser-use.com/llms.txt](https://docs.browser-use.com/llms.txt) (setup flow + challenge context included).

## How simple is it? (~592 lines of Python)

- `install.md` — first-time install and browser bootstrap
- `SKILL.md` — day-to-day usage
- `src/browser_harness/` — protected core package
- `agent-workspace/agent_helpers.py` — helper code the agent edits
- `agent-workspace/domain-skills/` — reusable site-specific skills the agent edits

## Contributing

PRs and improvements welcome. The best way to help: **contribute a new domain skill** under [agent-workspace/domain-skills/](agent-workspace/domain-skills/) for a site or task you use often (LinkedIn outreach, ordering on Amazon, filing expenses, etc.). Each skill teaches the agent the selectors, flows, and edge cases it would otherwise have to rediscover.

- **Skills are written by the harness, not by you.** Just run your task with the agent — when it figures something non-obvious out, it files the skill itself (see [SKILL.md](SKILL.md)). Please don't hand-author skill files; agent-generated ones reflect what actually works in the browser.
- Open a PR with the generated `agent-workspace/domain-skills/<site>/` folder — small and focused is great.
- Bug fixes, docs tweaks, and helper improvements are equally welcome.
- Browse existing skills (`github/`, `linkedin/`, `amazon/`, ...) to see the shape.

If you're not sure where to start, open an issue and we'll point you somewhere useful.

---

[The Bitter Lesson of Agent Harnesses](https://browser-use.com/posts/bitter-lesson-agent-harnesses) · [Web Agents That Actually Learn](https://browser-use.com/posts/web-agents-that-actually-learn)
