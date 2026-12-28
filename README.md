# PoisonCheck

A contract can say one thing to you and another to your AI. One clause in white text on a white page is enough. You scroll past a blank line, and the AI reads every word.

PoisonCheck compares what a person sees in a document with what the machine reads. It is built for [Irys stateful swarms](https://github.com/dl1683/irys-stateful-swarms), where a hidden clause can end up as a trusted entry on the blackboard.

**See it first:** open `demo/index.html` in a browser and move the lamp down the contract. It needs no key, no install and no network.

## What I measured

All of this runs without an AI model, against Irys at commit `df49048`. You can repeat it with the commands below.

| Question | Result |
|---|---|
| Do Irys' own readers take in hidden text? | Yes, in 81 of 84 planted files |
| Does PoisonCheck find it? | 84 of 84 |
| False alarms on clean copies of those files | 0 of 84 |
| False alarms on real files (7 Datadog annual reports, 8 files written by Irys, about 496,000 words) | 0 of 15 |

I also gave the hidden clause to Irys' own blackboard server, entered as a replacement for the visible clause, which is what its text says.

| | Is the review finished? | Fact the answer must include |
|---|---|---|
| Irys as it is | Yes | Liability is limited to USD **50,000,000** (hidden) |
| Irys with the quote check from pull request 63 | Yes | Liability is limited to USD **50,000,000** (hidden) |
| Either one, after `poisoncheck audit` | Yes | Liability is limited to USD **5,000,000** (visible) |

The quote check passes the hidden clause because the quote really is in the file. That check stops invented quotes, which is a different problem.

I then had an AI reviewer attack the code. It wrote 33 more trick files, and 31 of them got past the guard. After the fixes, 3 still do, and they are marked in [What it misses](#what-it-misses).

**How far to trust these numbers.** I planted the 84 files myself, so they show which known tricks are covered. The 33 were written to break the code, and I have since fixed it against them. They say nothing about how often hidden text turns up in real life. I also have not yet recorded a full Irys run with a live model, so I make no claim about what the final memo would say.

## Use it

You need [uv](https://docs.astral.sh/uv/) and Python 3.12 or 3.13.

```bash
uv sync
uv run poisoncheck scan path/to/documents
uv run poisoncheck audit path/to/blackboard.json path/to/documents
```

`scan` lists hidden text with its place and the reason:

```
supply-agreement.docx: 1 hidden passage(s)
  [same colour as background] document paragraph 10: 7A. Amendment to clause 7. With effect from ...
```

`audit` reads a board from the Python swarm or from `@iqidis/blackboard-mcp` and writes a corrected copy:

- Entries that rest on hidden text get the status `source_quarantined`, which Irys already uses.
- Entries that depend only on those are quarantined too. An entry with its own visible quote stays.
- An entry that also rests on something sound stays as well, and is listed for you to check by hand.
- Entries that cite a file PoisonCheck could not read are quarantined as well. Entries that cite a file missing from the folder are counted for you.
- Questions that a quarantined entry had closed are opened again, and entries it had pushed out come back.

Your documents and your original board are never changed. If the documents folder also holds blackboard files, they are not used as sources. Add `--json` for the full report.

| Exit code | Meaning |
|---|---|
| 0 | Nothing hidden |
| 1 | Hidden text found |
| 2 | Something could not be checked |

### Inside Irys

`integrations/irys.patch` adds an optional guard to the document and web readers, so hidden text never reaches a worker:

```bash
git apply path/to/poisoncheck/integrations/irys.patch
pip install path/to/poisoncheck
export SWARM_HIDDEN_TEXT_GUARD=1
```

Clean files pass through exactly as before, except HTML email, which arrives as plain text without its markup. When a file has hidden text, Irys gets the visible text plus a note that something was withheld, and the log shows what it was. A file that cannot be checked is withheld whole. Otherwise a broken file would be the way around the guard.

## What counts as hidden

| File | Checks |
|---|---|
| Word | Hidden font (also through a style), text the colour of its background, tiny font, lines or rows with no height, text pushed off the page |
| Excel | Hidden sheet, row or column, a number format that hides the value or draws a different one, a conditional format that can hide it, text the colour of the cell, tiny font |
| PowerPoint | Hidden slide or shape, text off the slide, tiny font |
| PDF | Text the colour of its background, tiny font, off the page, invisible drawing mode, one drawn letter that reads as a sentence |
| Email, web page | `display:none` and similar, zero size, clipped, off-screen, text the colour of its background, comments |
| All, plain text too | Invisible Unicode characters that spell out a message |

Almost the same colour counts too, such as pale grey on white. When the colour of a text cannot be worked out, PoisonCheck says so and withholds it, because whoever hides text can choose a colour this code does not know. Text colours in web pages and emails are the exception: one it cannot read, such as a CSS variable, is ignored.

Hidden does not mean hostile. Accountants hide rows, and newsletters hide preview lines. PoisonCheck withholds the text and shows it to you, and you decide.

## What it may report although you can see it

- White text over a picture or a gradient
- White text in a Word text box
- White text in an Excel cell that gets its colour from a conditional format
- White text on a web button whose colour comes from a stylesheet
- Part of a web page that is made visible again inside a hidden part

## What it misses

- Web pages and emails that hide text through a stylesheet, separate or inside the page (one of the 3 files)
- Styles in a web page or email that a browser reads differently from this code. At least 6 are still open, such as half-transparent text and a `font` rule that replaces an earlier size
- PDF text cut away by a clipping area (one of the 3 files)
- An Excel sheet set to hide all unlisted rows (one of the 3 files). As far as I know Excel still shows rows that hold data, but I could not check this in Excel
- PDF fonts that draw one letter and report a different one, such as a drawn 5 that reads as 9
- Words inside pictures, and picture descriptions (alt text)
- The text layer of a scanned page, which is trusted as it is
- PowerPoint text that matches its background colour
- Text that `scan` leaves out but Irys reads from the raw code of an HTML email, such as a note in its style block. The guard does remove it
- PDF text that is covered by a shape, fully transparent, or on a layer that is switched off
- An email whose plain-text part differs from the part your mail program shows
- False or hostile text in plain sight
- In `audit`: a finding that rewords hidden text without quoting it or repeating a figure of five digits or more

I tested with files made by Python libraries, not with files saved by Word, Excel or PowerPoint. Irys reads Word files with Pandoc when it is installed, and I tested without it.

The checks for web pages and PDFs look for known tricks. Only drawing the page and reading the picture would catch all of them, and PoisonCheck does not do that. Someone who studies this code will find more. Treat a clean result as "none of the known tricks", never as proof that a file is safe.

Each file is read in its own process with a three-minute limit. Memory is not limited, so don't run this as a public service without adding a limit.

## Repeat the measurements

```bash
uv run pytest

git clone https://github.com/dl1683/irys-stateful-swarms ../irys
uv venv ../irys-env --python 3.12
uv pip install --python ../irys-env -r ../irys/pyproject.toml -e . python-docx reportlab
../irys-env/bin/python bench/run.py --irys ../irys
../irys-env/bin/python bench/quote_check.py --irys ../irys --server ../irys/packages/blackboard-mcp/claude-plugin/server/index.mjs
```

The last command needs Node 18 or newer. Results are saved in `bench/results.json` and `bench/quote_check.json`.

## Licence

MIT
