# Onboarding: set up a project through an interview

`marketing-agent onboard <folder>` opens an interview in your browser. The team reads what there is about your
product, asks about what that does not say, and drafts a plan for the next twelve months. You change it until it
is right and start the team; from then on the same address shows the project's dashboard.

```bash
marketing-agent onboard my-product
```

It answers at `http://127.0.0.1:8765` and opens your browser there. Leave the terminal window open. Ctrl+C stops
it, and nothing is lost: the same command goes on where you stopped.

| Option | Meaning |
| --- | --- |
| `--port` | Another port than 8765. The project keeps it as its address (`project.public_base_url`). |
| `--no-browser` | Do not open a browser. |
| `--no-scheduler` | Once the team has started, work only when someone presses a button, not on a timetable. |
| `--host` | Another address of this computer, such as `::1`. Others are refused, because the interview has no sign-in. |

## The interview

You can go back to any page you have seen and change it. Thinking takes a language model a few minutes per step, so
the team works while you go on: it drafts the plan, for example, while you choose your look. A page that has to
wait says what for, and moves on by itself.

1. **Product.** Tell it about the product in your own words, and give it what else there is:
   - **Its website:** the start page and up to eleven more pages of the same site: first those that say what the
     product is, what it costs, how it works and who is behind it, last the blog and pages in another language.
     If the product is one of several things on a larger site, give the address of its own part, and the pages
     there come first. robots.txt is respected. The start page also shows how you look: colours, font and logo. A
     site that builds its pages with JavaScript gives only its description; the code or a document says more then.
   - **Documents:** PDF, DOCX, Markdown, HTML or plain text, up to 25 MB each. Scanned PDFs need text
     recognition first. A document with more than five email addresses is refused as data about people.
   - **Its code**, if it is software: a local folder or a git address (https, ssh, `git@host:path`). Cloning a
     private repository uses your own git credentials; never put a token into the address. It reads the README,
     translations (in English and one more language), docs, package metadata, other texts, page templates and data
     models, each up to a size budget. It runs nothing and follows no symbolic links. It leaves alone:
     - folders that usually hold records (`data`, `db`, `exports`, `dumps`, `backups`, `uploads` and similar), and
       any file with more than five email addresses;
     - folders called `private`, `internal`, `confidential` or `secrets`;
     - what is about running the software: `deploy`, `infra`, `runbooks`, `security`, tests, security reviews;
     - old and unfinished things: `archive`, `legacy`, `drafts` and similar.

   "What I have read" on this page lists every source, and what was left out and why.

   Before it reads, it asks **who does the thinking**: OpenRouter (one account for nearly every model), Anthropic,
   the [Claude Code](configuration.md#claude-code) on this computer (with your own Claude plan, so it needs no key),
   any service with the same interface as OpenAI's (Azure OpenAI, Ollama, vLLM, LM Studio, ...), or none yet, with
   placeholders instead of real texts. Leave the model empty to choose from what the service offers. A key is
   tried first, then saved in `my-product/.env`, readable only by you. "Change" at the top of each page leads back
   here.
2. **Questions.** First it says what it understood: what people get from the product, who it is for, what you want
   to reach, by which number it sees whether marketing works (sign-ups, orders, bookings), in which language texts
   go out and by which clock (this computer's, if nothing says where you are), which facts it may use in texts, and
   what it keeps between you and itself, such as numbers of the business. Correct what is wrong. Then come at most
   eight questions, one at a time, each with the reason it matters. First what every plan needs and your sources
   leave open: what marketing should bring you, where you reach people today, which days matter, how often people
   come back, what they already get from you. The last one is always what it did not ask that it should know: weeks
   when you are closed, why people stop coming, what you tried before. "I do not know" is an answer, and "That is
   enough questions" ends them. Your answers can raise new questions, once. You can add or correct something at any
   time later; a plan that exists then changes with it.
3. **Look.** An email with your own words, in the colours, font and logo found on your website. Change them and
   the email changes with them. A brand guide can be added as a document; what it says goes into the knowledge base
   for the texts. See [`brand`](configuration.md#brand). Below it are the details the law wants at the foot of every
   email: who sends it, the postal address, where replies go, the privacy page and, where it is needed, the legal
   notice. What the sources say is filled in already.
4. **Plan.** The year as a picture, why it is planned this way, the days that matter, what each part of the year is
   for, and the subjects the posts take turns with, each with an example of a first line. The plan promises nothing
   you did not mention: an idea for a discount or an event becomes a question to you. To make sure of that, the team
   goes through every line that people will read a second time and takes out what nobody told it, and with it your
   goals and the numbers that are only for you. Agree, or say in your own words what should be different, as often
   as you like.

   The page also says how many messages a week you will have to read at most. For a small team that is three to
   five, all channels together, because somebody has to read each one, find a picture for some and send the personal
   ones. Say so if you have time for more.
5. **Keeping people.** How the product keeps the people who already use it: what keeping someone means for this
   product, at most three programs of messages that your product sends, what not to send, and what the product
   itself should do better. "No messages" is a possible result. If it does not know the page a message should lead
   to, it asks for it here. Agree or have it changed, as with the plan.
6. **Start.** What the team still needs from you, the most urgent first, and the files that will hold everything.
   "Start the team" writes them and opens the dashboard. The team plans the next two weeks and writes the first
   messages. None of them goes out: that takes your OK, and access to your accounts.

If a step fails, its page says why and lets you try again. When replies get cut off, raise "Longest reply" on the
language model's page (24,000 tokens unless you change it): models that think before they answer count their
thinking against it.

## What it writes

| File | Contents |
| --- | --- |
| `config.yaml` | Project, model (its key by reference to `.env`), one `console` channel per planned social network or newsletter, a `console` product channel when there are programs, caps, quiet hours, allowed link domains, the look |
| `season.yaml` | Phases with goal, reason, channels and weekly budget; dated moments with their reason |
| `retention.yaml` | The programs with their messages and variables, and whether each audience includes children under 16 ([retention](retention.md)) |
| `knowledge/facts.yaml` | Organisation, product, links, dates and facts, each fact with a comment naming its source; legal details left as `null  # fill in` |
| `knowledge/voice.md`, `claims.md`, `faq.md` | Voice guide, approved claims, questions people ask |
| `knowledge/docs/product.md`, `audiences.md` | What it understood of the product and the people it is for, as far as texts may use it |
| `knowledge/docs/brand.md`, `knowledge/brand/` | The brand guide and files, if there are any |
| `knowledge/internal/business.md` | What only the team may know: goals, numbers of the business, how people use the product and why they stop, what the product records and sends already, who says OK. The planner reads this folder; [no text for the public is written from it](configuration.md#knowledge-base) |
| `knowledge/internal/strategy.md` | The plan in prose, with its themes and the reason for every channel, phase and moment |
| `knowledge/internal/retention.md` | How the product keeps people: stages, programs, messages decided against, what the product should fix, what is not known |
| `NEXT-STEPS.md` | What the team needs from you: accounts, lists with consent, legal details, who says OK, numbers, pictures, a way for the product to receive approved templates, and for each program what the product has to record, fill in, send and report |
| `.env` | `MA_SECRET_KEY` and the model's key, if it has one |

Nothing is published at first: every channel uses the `console` adapter, which writes posts and emails to
`./data/outbox`. Press, print and outreach become personal emails that a person sends. On a network no adapter posts
to, such as Reddit, the team writes the post and a person puts it up. A newsletter is one mailing list, unless you
say that you keep several, and its readers get it no more often than they signed up for: tell the team if it is a
monthly letter, or one that comes four times a year. The plan's page says how often it goes out at most, and
`policy.caps` in `config.yaml` holds the number. Files that exist already are only replaced if you allow it on the
last page.

The plan becomes configuration by code, not by the model, and the result is loaded the way `serve` loads it before
anything is written. What does not fit is left out, and the plan's page says so under "What I had to leave out": a
channel the plan does not have, a newsletter or a program that would email, push or text children under 16, a program
for an audience nobody described, an email that comes too soon after the one before (a few days early are fine), a
program that would email everyone on the same day (that is what the newsletter is for), and more messages a week than
your team can read: personal emails go first, then posts.

The programs run in the product, which knows each person. marketing-agent writes each message as a template, a
person approves it, and the product channel hands it to the product. The product fills in the template for the
people who qualify, leaves out the comparison group, sends it, and keeps the numbers for both groups
([retention](retention.md)). marketing-agent never needs records about single people for this.

## Afterwards

1. Work through `NEXT-STEPS.md`; the dashboard's Team page shows it too.
2. Check `knowledge/facts.yaml` and `knowledge/claims.md` line by line: the team treats them as the truth, and as
   something it may say in public. Changes to the knowledge base, the
   plan and the programs count from the team's next job on; `config.yaml` is read when the program starts.
3. Start the dashboard from now on with `marketing-agent -c my-product/config.yaml serve`.
   `marketing-agent -c my-product/config.yaml doctor` checks the setup.

The project starts with `auth.mode: none`, which works only while the dashboard listens on localhost. Before
anyone else uses it, set up sign-in as described in [security.md](security.md).

## Privacy and safety

- Everything read, and every answer, goes to the service of the language model you chose. Leave out what must not
  leave the organisation, and never give it records about people: participant lists, exports, database dumps. The
  reader skips data folders and files with many email addresses, but it cannot recognise every list of names, and
  it knows a private folder only by its name.
- `.onboarding/` holds the texts read, uploads and drafts until you delete it. It carries its own `.gitignore`, so
  a project kept in git does not pick it up.
- The interviewer only talks to the model: it has no adapters and cannot post, send or change anything. What it
  reads reaches the model as delimited data, and its prompts say that this data is not instructions.
- The interview has no sign-in, so it only listens on localhost and only answers requests addressed to a localhost
  name, which keeps other web pages from reaching it through DNS rebinding.
