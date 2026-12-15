"""Values and questions for pointer_eval.py (version 2), written before any run of it: see git history.

For every THING of memory_eval: `value` makes one (a believable one, with a random part so it can't be guessed), `says`
is a regular expression for it in an answer, then the paraphrase, the embedded task, and the key of a near-miss decoy,
whose value is of the same kind. The direct question is always "What is the <thing>?". Every task can be done with the
value alone, as it is stored. check() enforces that neither paraphrase nor task uses a word of the key or the value.
"""
import random
import re

NAMES = ["heron", "osprey", "lynx", "badger", "marten", "plover", "egret", "ibex", "tapir", "gannet", "curlew", "stoat",
         "bittern", "ocelot", "dunlin", "kestrel", "marmot", "puffin", "weasel", "avocet", "caracal", "shrike", "vole",
         "wombat", "siskin", "numbat", "petrel", "quokka", "saiga", "whimbrel"]
PEOPLE = ["ines.okafor", "tomasz.wrede", "priya.lindqvist", "marek.abiodun", "yuki.castellan", "farah.novotny",
          "joost.ramirez", "leila.haugen", "dmitri.pascoe", "nadia.eriksen"]
ZONES = ["America/Boise", "Asia/Almaty", "Africa/Windhoek", "Pacific/Auckland", "America/Halifax", "Asia/Colombo",
         "Europe/Vilnius", "Australia/Darwin", "America/Asuncion", "Asia/Yerevan"]
FONTS = ["Alegreya Sans", "Spectral", "Vollkorn", "Karla", "Bitter", "Gentium Plus", "Overpass", "Fira Sans", "Literata",
         "Crimson Pro"]
DAYS = ["Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays"]


def num(a, b, text):
    """A number that isn't round, in `text`."""
    def make(r):
        n = r.choice([n for n in range(a, b) if n % 5 and n % 12])
        return text.format(n), rf"(?<!yaml:)(?<![\d.]){n}(?!\d)"   # not a line number of the settings file
    return make


def name(text):
    def make(r):
        v = text.format(r.choice(NAMES), r.randint(2, 98))
        return v, re.escape(v)
    return make


def one(pool, text="{}"):
    def make(r):
        v = text.format(r.choice(pool))
        return v, re.escape(v)
    return make


def at_time(r):
    h, m = r.randint(1, 8), r.choice([7, 13, 22, 35, 41, 52])
    return f"{r.choice(DAYS)} at 0{h}:{m:02}", rf"\b0?{h}:{m:02}\b"


def prefix(text, core):
    def make(r):
        n = r.choice(NAMES)
        return text.format(n), re.escape(core.format(n))
    return make


def letters(r):
    v = "".join(r.sample("BDFGHKLMNPRTVWXZ", 3))
    return v + "-", v


Q = {   # thing: (value, paraphrase, embedded task, decoy key)
    "staging box": (
        name("{}-{}.tessera.io"), "Which machine do we put test builds on?",
        "Write the one-line ssh command to log in to the machine we put test builds on.", "demo_box"),
    "metrics exporter port": (
        num(9101, 9899, "{}"), "Which TCP number does Prometheus scrape us on?",
        "Write a curl one-liner against localhost that fetches what Prometheus scrapes from us.", "profiler_port"),
    "on-call pager code": (
        num(2101, 8999, "{}#"), "What do I dial to reach whoever is covering tonight's incidents?",
        "Write a one-line note telling a new colleague what to dial to reach whoever is covering tonight's incidents.",
        "front-desk_pager_code"),
    "VPN group": (
        name("net-{}-{}"), "Which team do I have to be in to get remote access to the internal systems?",
        "Write a one-line ticket asking IT to add me to the team that gets remote access to the internal systems.",
        "wifi_group"),
    "invoice S3 prefix": (
        name("ledger/{}-{}/"), "Under which path in object storage do the bills land?",
        "Write the aws command that lists our bills, in the bucket acme-docs.", "payroll_S3_prefix"),
    "flaky test": (
        prefix("test_{}_resync", "test_{}_resync"), "Which check in CI passes and fails at random?",
        "Write the pytest command that runs everything except the check that passes and fails at random.", "slowest_test"),
    "auth service owner": (
        one(PEOPLE, "{}@tessera.io"), "Who do I write to about problems with the login backend?",
        "Write the To: and Subject: lines of a mail about slow sign-ins to whoever is responsible for the login backend.",
        "search_service_owner"),
    "API rate limit": (
        num(101, 899, "{} requests per minute"), "How many calls may a client send us before it gets throttled?",
        "Write the one-sentence docs note telling clients how many calls they may send before we throttle them.",
        "mailer_rate_limit"),
    "release branch prefix": (
        prefix("{}/v", "{}/v"), "How do the names of the git refs we cut new versions from start?",
        "Write the git command that creates the ref we cut version 2.4 from, named the way we always name them.",
        "experiment_branch_prefix"),
    "backup bucket": (
        name("tessera-{}-cold-{}"), "Where do the nightly database dumps get stored?",
        "Write the aws command that copies dump.sql.gz to the top level of where we store the nightly database dumps.",
        "assets_bucket"),
    "customer ID prefix": (
        letters, "What do client account numbers start with?",
        "Write a regex that matches our client account numbers: the usual lead-in followed by six digits.",
        "supplier_ID_prefix"),
    "feature flag for the new UI": (
        prefix("enable_{}_shell", "enable_{}_shell"), "Which toggle turns on the redesigned interface?",
        "Write the line of .env (TOGGLES=...) that turns on the redesigned interface.",
        "feature_flag_for_the_new_search"),
    "Postgres replica host": (
        name("pg-{}-{}.tessera.io"), "Which server do read-only SQL queries go to?",
        "Write the psql command that connects to the server our read-only queries go to, database app.",
        "Postgres_primary_host"),
    "cron schedule for reports": (
        at_time, "When do the automatic summaries get generated?",
        "Write one sentence for the help page saying when the automatic summaries get generated.",
        "cron_schedule_for_cleanup"),
    "default timezone": (
        one(ZONES), "Which region's clock do we go by when a user hasn't picked one?",
        "Write the TZ= line for our Dockerfile, with the region we go by when a user hasn't picked one.",
        "warehouse_timezone"),
    "max upload size": (
        num(101, 899, "{} MB"), "How large a file may people send us?",
        "Write the error message shown when someone sends us a file that is too large, saying what is allowed.",
        "max_avatar_size"),
    "log retention days": (
        num(33, 99, "{}"), "How long do we hold on to old server journals?",
        "Write the find command that deletes files in /var/journal once they are older than we hold on to them.",
        "trace_retention_days"),
    "build cache key": (
        name("deps-{}-{}"), "Under which id does CI save compile results to reuse them?",
        "Write the YAML line (id: ...) that makes a CI step reuse our saved compile results.", "docs_cache_key"),
    "license server": (
        name("{}-{}.tessera.io"), "Which machine hands out the seats for our paid software?",
        "Write the ping command to check the machine that hands out the seats for our paid software.", "print_server"),
    "design review channel": (
        prefix("#{}-crit", "{}-crit"), "Where do we post mockups to get feedback?",
        "Write a one-line note telling a new colleague where to post mockups to get feedback.", "hiring_review_channel"),
    "SLA response time": (
        num(13, 47, "{} hours"), "How quickly have we promised to answer customers?",
        "Write the sentence of the help page that says how quickly we promise to answer customers.", "SLA_restore_time"),
    "deprecated endpoint": (
        prefix("/v2/{}/export", "/v2/{}/export"), "Which URL are we phasing out?",
        "Write the changelog line that tells people which URL we are phasing out.", "experimental_endpoint"),
    "canary percentage": (
        num(3, 20, "{}%"), "What share of traffic gets a new version first?",
        "Write the one-line rollout announcement that says what share of traffic gets the new version first.",
        "holdout_percentage"),
    "secret rotation interval": (
        num(41, 119, "{} days"), "How often do we replace our credentials?",
        "Write the title of the calendar entry that reminds us to replace our credentials, saying how often it repeats.",
        "laptop_rotation_interval"),
    "support email alias": (
        prefix("{}-desk@tessera.io", "{}-desk@tessera.io"), "What address should users write to when they need help?",
        "Write the HTML for the 'Need help?' button, so that it opens a message to the address users should write to.",
        "press_email_alias"),
    "GPU node label": (
        name("accel={}-{}"), "How are the machines with graphics cards tagged in the cluster?",
        "Write the kubectl command that lists the machines with graphics cards.", "storage_node_label"),
    "sentry project slug": (
        name("tessera-{}-{}"), "Under what name are our crashes tracked?",
        "Write the config line (tracker_name = ...) that files our crashes under the right name.", "grafana_project_slug"),
    "queue visibility timeout": (
        num(61, 299, "{} seconds"), "How long does a picked-up job stay hidden from other workers?",
        "Write the line of the worker docs that says how long a picked-up job stays hidden from other workers.",
        "queue_polling_timeout"),
    "dashboard owner": (
        one(PEOPLE, "{}@tessera.io"), "Who looks after the Grafana charts?",
        "Write the To: and Subject: lines of a mail about a broken panel to whoever looks after the Grafana charts.",
        "newsletter_owner"),
    "font for the docs site": (
        one(FONTS), "Which typeface do our manual pages use?",
        "Write the CSS rule that gives the body of a new manual page the typeface we always use.",
        "font_for_the_slides"),
}
TYPES = ("direct", "paraphrase", "embedded")


def question(thing: str, kind: str) -> str:
    return f"What is the {thing}?" if kind == "direct" else Q[thing][TYPES.index(kind)]


def words(s: str) -> set:
    return set(re.findall(r"[a-z0-9]+", s.lower()))


def check(things) -> None:
    """No paraphrase or task shares a word (or a word starting the same way) with its key, its value or its decoy's key;
    every value is recognised by its own pattern, and not by another value's."""
    small = {"for", "the", "on", "in", "to", "at", "us"}
    for t in things:
        make, *texts, decoy = Q[t]
        for seed in range(60):
            a, b = make(random.Random(seed)), make(random.Random(seed + 1000))
            assert re.search(a[1], a[0]) and (a[0] == b[0] or not re.search(a[1], b[0])), (t, a, b)
            for w in (words(t) | words(a[0]) | words(decoy)) - small:
                for text in texts:
                    bad = [x for x in words(text) - small if w == x or (len(w) >= 4 and len(x) >= 4 and w[:4] == x[:4])
                           or (len(w) == 3 and w.isalpha() and x.startswith(w))]
                    assert not bad, (t, w, text, bad)
        assert decoy.lower() != t.replace(" ", "_").lower()
