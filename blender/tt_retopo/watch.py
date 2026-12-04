"""Watch window for a TT_retopo Claude job: follows the job's claude_stream.jsonl (Claude Code's
stream-json output) and prints each step readably. Read-only: it never talks to Claude or Blender,
and closing it doesn't stop the job.

    python watch.py <work folder>/claude_stream.jsonl "<title>"
"""
import json
import os
import sys
import time

CODE_LINES = 30        # lines of each code block shown
RESULT_CHARS = 700     # characters of each tool result shown

GREY, CYAN, GREEN, YELLOW, RED, BOLD, END = ("\033[90m", "\033[96m", "\033[92m", "\033[93m", "\033[91m",
                                             "\033[1m", "\033[0m")


def _setup(title):
    if os.name == "nt":
        os.system("")                          # turn on ANSI colors in the Windows console
        os.system("title %s" % title.replace("&", "and").replace("|", "/"))
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass


def _stamp(t0):
    s = int(time.time() - t0)
    return "%s[%d:%02d]%s " % (GREY, s // 60, s % 60, END)


def _short(text, n):
    text = text.strip()
    return text if len(text) <= n else text[:n] + " ...(%d more chars)" % (len(text) - n)


def _tool_result(block):
    content = block.get("content")
    parts = content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
    out = []
    for p in parts:
        if p.get("type") == "image":
            out.append("[screenshot]")
        elif p.get("type") == "text":
            out.append(p.get("text", ""))
    text = "\n".join(out)
    try:                                       # the Blender bridge answers in JSON: show it compactly
        data = json.loads(text)
        text = json.dumps(data.get("result", data), ensure_ascii=False)
    except (ValueError, AttributeError):
        pass
    color = RED if block.get("is_error") or '"status": "error"' in text or '"status":"error"' in text else GREY
    return color + "  -> " + _short(text, RESULT_CHARS).replace("\n", "\n     ") + END


def show(ev, t0, step):
    kind = ev.get("type")
    if kind == "system" and ev.get("subtype") == "init":
        print(_stamp(t0) + "%sClaude started%s (model %s)" % (BOLD, END, ev.get("model", "?")))
    elif kind == "assistant":
        for b in ev.get("message", {}).get("content", []):
            if b.get("type") == "text" and b.get("text", "").strip():
                print(_stamp(t0) + CYAN + b["text"].strip() + END)
            elif b.get("type") == "tool_use":
                step[0] += 1
                name = b.get("name", "").split("__")[-1]
                inp = b.get("input") or {}
                print(_stamp(t0) + "%sStep %d: %s%s" % (YELLOW, step[0], name, END))
                code = inp.get("code")
                if code:
                    lines = code.rstrip().splitlines()
                    for line in lines[:CODE_LINES]:
                        print(GREY + "  | " + END + line)
                    if len(lines) > CODE_LINES:
                        print(GREY + "  | ...(%d more lines)" % (len(lines) - CODE_LINES) + END)
                elif inp:
                    print(GREY + "  " + _short(json.dumps(inp, ensure_ascii=False), 300) + END)
    elif kind == "user":
        content = ev.get("message", {}).get("content", [])
        for b in content if isinstance(content, list) else []:
            if b.get("type") == "tool_result":
                print(_tool_result(b))
    elif kind == "result":
        ok = not ev.get("is_error")
        print()
        print(_stamp(t0) + (GREEN + BOLD + "Finished" if ok else RED + BOLD + "Failed") + END +
              "  ($%.2f, %s steps, %ds)" % (ev.get("total_cost_usd") or 0, ev.get("num_turns", "?"),
                                            (ev.get("duration_ms") or 0) // 1000))
        print((GREEN if ok else RED) + (ev.get("result") or "").strip() + END)
        return True
    return False


def main():
    path, title = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else "Claude job")
    _setup("TT_retopo watch: " + title)
    print(BOLD + "TT_retopo - watching " + title + END)
    print(GREY + "Read-only: closing this window doesn't stop the job (use the X in Blender's panel)." + END)
    print()
    t0, step, done, pos, buf = time.time(), [0], False, 0, ""
    waited = 0.0
    while not done:
        if not os.path.exists(path):
            if waited == 0:
                print(GREY + "Waiting for the hidden Blender to start..." + END)
            time.sleep(0.5)
            waited += 0.5
            continue
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(pos)
            chunk = f.read()
            pos = f.tell()
        if not chunk:
            time.sleep(0.5)
            continue
        buf += chunk
        *lines, buf = buf.split("\n")
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                print(RED + line + END)        # CLI error text (not logged in, crash, ...)
                continue
            if show(ev, t0, step):
                done = True
    print()
    input(GREY + "Press Enter to close this window." + END)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
