# Onboarding: set up a project through an interview

`marketing-agent onboard <folder>` opens a guided interview in the browser. It learns the product from what you
give it, asks about what that does not say, drafts a marketing plan with a reason for every part, and writes the
project files that the rest of marketing-agent runs on. You review everything before a file is written.

```bash
marketing-agent onboard my-product      # then open http://127.0.0.1:8765/
```

The interview keeps its progress in `my-product/.onboarding/`, so you can stop it (Ctrl+C) and continue later.

## The steps

1. **Model.** Choose the language model the team works with: OpenRouter (one key for models from many
   vendors), Anthropic, any OpenAI-compatible service (Ollama, vLLM, Azure OpenAI, ...), or an offline trial
   with placeholder answers. The key is saved in `my-product/.env`, readable only by its owner, and the step
   sends one short test request. "Longest reply" (24,000 tokens by default) caps each answer; reasoning
   models count their thinking against it, so raise it if a step stops because a reply was cut off. The
   project keeps the same limit.
2. **Sources.** Describe the product in your own words, and give whatever else exists:
   - **Website:** the start page and up to eleven more pages of the same site, about and FAQ pages first.
     robots.txt is respected. A site that builds its pages with JavaScript gives only its page descriptions;
     the step says so, and the repository or a document is then the better source.
   - **Code repository:** a local folder or a git address (https, ssh, `git@host:path`). Cloning a private
     repository uses your own git credentials; never put a token into the address. READMEs, docs, package
     metadata, translation files, page templates and data-model files are read, up to a size budget. Nothing
     in the repository is run, and symbolic links are not followed. Folders that usually hold records (`data`,
     `database`, `db`, `exports`, `dumps`, `backups`, `seeds`, `fixtures`, `uploads` and their singular forms)
     are not read, nor is any file with more than five email addresses; the step lists what it left out.
   - **Documents:** PDF, DOCX, Markdown, HTML or plain text, up to 25 MB each. Scanned PDFs need text
     recognition first. A document with more than five email addresses is refused as data about people.

   The text read is sent to the model, which drafts a profile: what the product is, its audiences (marking
   those that include children under 16, and how the product may contact each once they use it), facts with
   their source, links, dates, the data you have, your goals, its voice, approved claims and an FAQ. It also
   describes how people use the product: what they get from it and when they first get it, how often and how
   long they use it, what the organisation needs from them, where they stop, the channels the product
   controls, the messages it already sends, and what it records about each user (as descriptions, never
   records).
3. **Interview.** One question at a time, most important first, each with the reason it matters. Answer, skip,
   or correct anything in the profile in your own words. Continue whenever you have said enough.
4. **Brand kit.** Upload logos, artwork, fonts and guidelines, and give colours and fonts, or say there is
   none. Text from uploaded guidelines (PDF, DOCX, Markdown) becomes part of the knowledge base. For emails,
   give the logo's https address on your website: the first colour becomes the colour of buttons and links,
   the first font the font ([`brand`](configuration.md#brand)).
5. **Plan.** A plan for the next twelve months: the strategy, channels (social, email, press, print,
   outreach) with the audiences they reach, phases with goals and weekly budgets, dated moments, and how success
   is measured. Each part says why. Comment in your own words to have it revised.
6. **Retention.** How the product keeps the people who already use it, decided the way an experienced head of
   marketing would: what keeping someone means for this product; the stages each audience goes through after
   joining (including the people who decide or pay), and for each whether a message, a change to the product
   or nothing is the answer; then at most three programs to start with. A program says whom it is for, what
   they need at that moment, what triggers it in the product's records, the channel (email, in-app, push or
   SMS), its messages and what the product fills in for each person, its limits and consent, a hypothesis,
   the number that shows whether it works, and the share of people who get nothing so its effect can be
   measured. The strategy also lists the messages it decided against, what the product should
   fix, and what is not known yet. "No programs" is a possible answer. Comment to have it revised.
7. **Review.** Every file as it will be written, what was adjusted while turning the plan into configuration,
   and a checklist of what the team still needs from you, ordered by impact. Create the project when it looks
   right.

## What it writes

| File | Contents |
| --- | --- |
| `config.yaml` | Project, model (key by reference to `.env`), one `console` channel per planned social network or email list, a `console` product channel when there are retention programs, caps, quiet hours, allowed link domains |
| `season.yaml` | Phases with goal, reason, channels and weekly budget; dated moments with their reason |
| `retention.yaml` | The retention programs with their messages and variables, and whether each audience includes children under 16 ([retention](retention.md)) |
| `knowledge/facts.yaml` | Organisation, product, links, dates and facts, each fact with a comment naming its source; legal details left as `null  # fill in` |
| `knowledge/voice.md`, `claims.md`, `faq.md` | Voice guide, approved claims, questions people ask |
| `knowledge/docs/product.md`, `audiences.md`, `strategy.md` | The profile and the plan in prose, including the reason for every channel, phase and moment |
| `knowledge/docs/retention.md` | The retention strategy: what keeping someone means, stages, programs, messages decided against, product fixes, unknowns |
| `knowledge/docs/brand.md`, `knowledge/brand/` | The brand kit, if there is one |
| `NEXT-STEPS.md` | What the team needs from you: accounts, lists with consent, legal details, approvers, data exports, images, a way for the product to receive approved templates, and for each retention program what the product has to record, fill in, send and report |
| `.env` | `MA_SECRET_KEY` and the model key |

Nothing is published from the start: every channel uses the `console` adapter, which writes posts and emails to
`./data/outbox`. Press, print and outreach become outreach drafts (always draft-only); a person sends them.
Existing files are only replaced if you allow it on the review page.

The plan is turned into configuration by code, not by the model, and the result is loaded the way `serve`
loads it before anything is written. What does not fit is left out and listed on the review page: an
unknown channel, a budget for something other than posts, emails and outreach, an email moment without an
audience the list may mail, an email list for an audience of children under 16, a retention program for an
audience the profile does not know, one that would email, push or text children under 16, or one without
messages.

Retention programs run in the product, which knows each person. marketing-agent writes each message as a
template, a person approves it, and the product channel hands it to the product. The product fills in the
template for the people who qualify, leaves out the comparison group, sends it, and keeps the numbers for both
groups ([retention](retention.md)). This system never needs records about individual people for it.

## Afterwards

1. Read `NEXT-STEPS.md`.
2. Check `knowledge/facts.yaml` line by line: agents treat it as the truth.
3. `marketing-agent -c my-product/config.yaml doctor`, then `serve`.

The generated config uses `auth.mode: none`, which works only while the dashboard listens on localhost. Before
anyone else uses it, set up sign-in as described in [security.md](security.md).

## Privacy and safety

- Everything read from the sources, and every answer, goes to the model provider you chose. Leave out what
  must not leave the organisation, and never give it records about people: participant lists, exports,
  database dumps. The reader skips data folders and files with many email addresses, but it cannot recognise
  every list of names, so point it at product material only.
- `.onboarding/` holds the text read, uploads and the drafts until you delete it. It carries its own
  `.gitignore`, so a project kept in git does not pick it up.
- The onboarding agent only talks to the model: it has no adapters and cannot post, send or change anything.
  Source text reaches it as delimited data, and its prompts say that this data is not instructions.
- The interview has no sign-in, so it only listens on localhost and only answers requests addressed to a
  localhost name, which keeps web pages from reaching it through DNS rebinding.
