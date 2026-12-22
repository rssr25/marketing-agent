# Compliance

This is technical guidance, not legal advice. Settle these points with your data protection officer or a
lawyer before sending. It is written with German and EU rules in mind because that is where the project
started; check the rules of your own jurisdiction.

## Email consent

- In Germany, email advertising needs the recipient's prior, express consent, for businesses and
  organisations as well as consumers (UWG § 7). What counts as advertising is read broadly. Whether a message
  to a school about a free offer counts is a legal question, not something the software decides.
- Email providers forbid purchased or scraped lists and can suspend accounts that use them.
- The software supports this as follows:
  - every audience declares its `basis` (`consent` or `service`), and every send records it in the audit log;
  - the SMTP channel only mails contacts with a recorded consent timestamp and source, never re-subscribes
    someone who unsubscribed, and adds a one-click unsubscribe link and header to every message;
  - the Scout never adds addresses to any list, and outreach is always draft-only.
- Grow lists with consent: an unticked "keep me informed" box with double opt-in at registration, and QR codes
  on printed material that lead to an opt-in form.

## Open and click tracking

Email providers count opens with an invisible image and clicks by routing links through their own servers.
Both record what one recipient did. Decide with your data protection officer whether to keep them on and
what your consent text has to say about them; providers let you turn either off. marketing-agent imports
only each campaign's totals, never who opened or clicked. Sign-ups are counted from the UTM tags the product
stores with each registration; the product exports daily counts only ([measurement](measurement.md)).

## Service messages

Reminders to people who registered (for example "door 3 is still open until Sunday") may be service messages
rather than advertising. Mark such audiences `basis: service` only after your DPO agrees, and keep them
strictly about the service the person signed up for. Retention programs state their basis in `consent`
([retention](retention.md)); the product sends them, so it has to keep to that basis and to unsubscribes.

## Minors

Programs for school students reach minors. Address teachers and parents in promotion; never name, quote or
show individual students without written permission (the Writer and Checker are instructed accordingly); ask
your DPO what existing registration data allows before contacting past participants. Paid advertising aimed at
under-18s is heavily restricted on the major platforms.

Retention programs never email, push or text an audience that includes children under 16: only in-app
messages may reach them. `retention.yaml` does not load otherwise, and the Checker and the Publisher refuse
such a template again.

## Platforms

- LinkedIn forbids bots and unauthorised automation for messages and posts. Post through the official API
  (directly or through Postiz); have people send direct messages themselves.
- Instagram stories can only be published by API from Business accounts. Mark AI-generated images in
  `assets.yaml` (`ai_generated: true`) so the publish call sets Meta's AI label.
- Each network's terms change; review them when you connect a channel.

## Records

The audit log keeps who approved what, when, with which content hash, and on which legal basis each campaign
was sent. Contacts keep their consent timestamp and source, and their unsubscribe time.
