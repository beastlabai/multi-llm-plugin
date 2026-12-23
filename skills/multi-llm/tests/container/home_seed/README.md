# `home_seed/<id>/` — minimum synthesized config, value-free and tracked

Every container row starts each identity at its **first-run posture** in a fresh
tmpfs `$HOME`, which is the point: it is the state a real user's machine is never
in, and therefore the one nothing else tests. These templates are the measured
minimum that lets each CLI start non-interactively, pass the executor's own
credential probe, and run without stopping to ask for approval.

**They contain no values.** Every credential field is an empty string or a
`{{placeholder}}` the entrypoint or the PATH wrapper substitutes at row start —
with the *fake* per-exec stub session key on the provider lane, and on the host
lane with whatever `creds.yaml` resolved. That is why `.gitignore` anchors its
credential rules by path (`**/.codex/auth.json`) and then negates this whole
directory back in: a bare `*auth.json` would silently untrack these files —
`git add` appears to succeed, `git ls-files` never lists them, the committed-secret
scanner never walks them, and the build context ships without them — surfacing
three phases later as an opencode row that dies on `not_authenticated`.

## Measured, not assumed (Phase 1)

| id | file | why it is needed |
| --- | --- | --- |
| `codex` | `.codex/config.toml` | selects the stub provider; **`$CODEX_HOME` must also point here and the directory must exist** — codex exits 1 with "CODEX_HOME points to … but that path does not exist", and a *relative* `$HOME` makes it resolve `~/.codex` against nothing and fall straight through to `api.openai.com` |
| `codex` | `.codex/auth.json` | `codex login status` prints "Not logged in" and exits **1** without it, and `classify_auth_probe` reads that as `False` — so `install-host codex` fails row 5 and `preflight_runner` refuses the batch before the first stub call |
| `opencode` | `.local/share/opencode/auth.json` | OpenCode 2 keeps credentials in its database and imports this file when it creates one, so a fresh home's `opencode auth list` reports it |
| `claude-code` | `.claude.json` | onboarding + a trust entry for `/work/sample-project`; the real `~/.claude.json` is deny-listed (87 KB of per-project history and MCP definitions that routinely embed third-party keys), so this is synthesized instead of mounted |

**An opencode negative auth row removes that file.** A home without it answers
`opencode auth list --format json` with `[]` and exit 0, which the adapter reads
as logged out. Unlike codex, opencode itself does not fail: the refusal is ours.
