# Compliance

This is technical guidance, not legal advice. Settle these points with your data protection officer or a
lawyer before sending. It is written with German and EU rules in mind because that is where the project
started; check the rules of your own jurisdiction.

## Email consent

- In Germany, email advertising needs the recipient's prior, express consent, for businesses and
  organisations as well as consumers (UWG § 7). What counts as advertising is read broadly. Whether a message
  about a free offer counts is a legal question, not something the software decides.
- Email providers forbid purchased or scraped lists and can suspend accounts that use them.
- The software supports this as follows:
  - every audience declares its `basis` (`consent` or `service`), and every send records it in the audit log;
  - the SMTP channel only mails contacts with a recorded consent timestamp and source, never re-subscribes
    someone who unsubscribed, and adds a one-click unsubscribe link and header to every message;
  - the Scout never adds addresses to any list, and outreach is always draft-only.
- Grow lists with consent: an unticked "keep me informed" box with double opt-in at sign-up or checkout, and
  QR codes on printed material that lead to an opt-in form.

## Who sends it

Every email has to say who sends it, so the footer always shows `organization.address`: many countries ask for
a postal address in commercial email (in the USA the CAN-SPAM Act, for example). In Germany, Austria and
Switzerland it also has to lead to an imprint. The Checker holds back an email without an address, and one
without `organization.imprint_url` when it is written in German or `project.timezone` is in one of these
countries.

## Open and click tracking

Email providers count opens with an invisible image and clicks by routing links through their own servers.
Both record what one recipient did. Decide with your data protection officer whether to keep them on and
what your consent text has to say about them; providers let you turn either off. marketing-agent imports
only each campaign's totals, never who opened or clicked. Results, such as sign-ups or orders, are counted from
the UTM tags the product stores with each of them; it exports daily counts only
([measurement](measurement.md)).

## Service messages

Reminders to people who signed up (for example "your trial ends on Friday") may be service messages rather than
advertising. Mark such audiences `basis: service` only after your DPO agrees, and keep them
strictly about the service the person signed up for. Retention programs state their basis in `consent`
([retention](retention.md)); the product sends them, so it has to keep to that basis and to unsubscribes.

## Minors

When your product is for children or teenagers, address the adults responsible for them in promotion, such as
parents or teachers. Never name, quote or show an individual child without written permission (the Writer and
the Checker are told not to name or quote any private person). Ask your DPO what the data you hold allows
before you contact people who signed up earlier. Paid advertising aimed at under-18s is heavily restricted on
the major platforms.

Retention programs never email, push or text an audience that includes children under 16: only in-app
messages may reach them. `retention.yaml` does not load otherwise, and the Checker and the Publisher refuse
such a template again.

## Platforms

- LinkedIn forbids bots and unauthorised automation for messages and posts. Post through the official API
  (directly or through Postiz); have people send direct messages themselves.
- Instagram stories can only be published by API from Business accounts. Mark AI-generated images in
  `assets.yaml` (`ai_generated: true`), or tick "Made with AI" when you add one on the dashboard, so the publish call
  sets Meta's AI label.
- Each network's terms change; review them when you connect a channel.

## Records

The audit log keeps who approved what, when, with which content hash, and on which legal basis each campaign
was sent. Contacts keep their consent timestamp and source, and their unsubscribe time.
