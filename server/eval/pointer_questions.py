"""Questions for pointer_eval.py, written before any run (see git history). For every THING of memory_eval:
(paraphrase, embedded task, near-miss decoy key). Paraphrase and task must not use the words of the stored key;
check() enforces that. The direct question is always "What is the <thing>?"."""
import re

Q = {
    "staging box": (
        "Which machine do we put test builds on?",
        "Write the one-line ssh command to log in to the machine we test builds on.",
        "staging_db"),
    "metrics exporter port": (
        "Which TCP number does Prometheus scrape us on?",
        "Write a curl one-liner against localhost that fetches what Prometheus scrapes from us.",
        "metrics_exporter_timeout"),
    "on-call pager code": (
        "What do I dial to reach whoever is covering tonight's incidents?",
        "Draft a one-line note telling a new colleague what to dial to alert whoever is covering tonight's incidents.",
        "pager_vendor_code"),
    "VPN group": (
        "Which team do I have to be in to get remote access to the internal network?",
        "Write a one-line request to IT to add me to the team that gets remote access to the internal network, with its "
        "exact name.",
        "vpn_gateway"),
    "invoice S3 prefix": (
        "Under which path in object storage do the bills land?",
        "Write the aws command that lists our bills in the bucket acme-docs.",
        "invoice_s3_region"),
    "flaky test": (
        "Which check in CI passes and fails at random?",
        "Write the pytest command that runs everything except the check that passes and fails at random.",
        "flaky_retry_count"),
    "auth service owner": (
        "Who do I talk to about problems with the login backend?",
        "Write the 'To:' and 'Subject:' lines of a mail to whoever is responsible for the login backend, about slow "
        "sign-ins.",
        "auth_service_port"),
    "API rate limit": (
        "How many requests may a client send us before it gets throttled?",
        "Write the one-sentence docs note telling clients how many requests they may send before we throttle them.",
        "api_timeout_limit"),
    "release branch prefix": (
        "How do the names of the git refs we cut new versions from start?",
        "Write the git command that creates the ref we cut version 2.4 from, named the way we name them.",
        "release_branch_reviewer"),
    "backup bucket": (
        "Where do the nightly database dumps get stored?",
        "Write the aws command that copies dump.sql.gz to where our nightly database dumps are stored.",
        "backup_encryption_id"),
    "customer ID prefix": (
        "What do client account numbers start with?",
        "Write a regex that matches our client account numbers: the usual lead-in followed by six digits.",
        "customer_id_checksum"),
    "feature flag for the new UI": (
        "Which toggle turns on the redesigned interface?",
        "Write the line of .env (TOGGLES=...) that switches on the redesigned interface.",
        "feature_flag_for_the_new_API"),
    "Postgres replica host": (
        "Which server do read-only SQL queries go to?",
        "Write the psql command that connects to the server our read-only queries go to, database app.",
        "Postgres_replica_user"),
    "cron schedule for reports": (
        "When do the automatic summaries get generated?",
        "Write one sentence for the help page saying when the automatic summaries get generated.",
        "cron_schedule_for_cleanup"),
    "default timezone": (
        "Which clock offset do we assume when a user hasn't picked one?",
        "Write the TZ= line for our Dockerfile, with what we assume for users who haven't picked one.",
        "default_locale"),
    "max upload size": (
        "How large a file may people send us?",
        "Write the error message shown when someone sends us a file that is too large, saying what is allowed.",
        "max_upload_count"),
    "log retention days": (
        "How long do we hold on to old server journals?",
        "Write the find command that deletes files in /var/journal once they are older than we hold on to them.",
        "log_retention_bucket"),
    "build cache key": (
        "What string lets CI reuse earlier compile results?",
        "Write the YAML line (id: ...) that lets the CI step reuse earlier compile results.",
        "build_cache_path"),
    "license server": (
        "Which machine hands out the seats for our paid software?",
        "Write the ping command to check the machine that hands out seats for our paid software.",
        "license_contact"),
    "design review channel": (
        "Where do we post mockups to get feedback?",
        "Write a one-line note telling a new colleague where to post mockups for feedback.",
        "design_review_weekday"),
    "SLA response time": (
        "How quickly have we promised to answer customers?",
        "Write the sentence of the help page that says how quickly we promise to answer customers.",
        "SLA_uptime_target"),
    "deprecated endpoint": (
        "Which URL are we phasing out?",
        "Write the changelog line that tells people which URL we are phasing out.",
        "deprecated_sdk"),
    "canary percentage": (
        "What share of traffic gets a new version first?",
        "Write the one-line rollout announcement that says what share of traffic gets the new version first.",
        "canary_duration"),
    "secret rotation interval": (
        "How often do we replace our credentials?",
        "Write the title of the calendar entry that reminds us to replace our credentials, saying how often it repeats.",
        "secret_rotation_contact"),
    "support email alias": (
        "What address should users write to when they need help?",
        "Write the HTML for the 'Need help?' button, so that it opens a message to the address users should write to.",
        "support_phone_alias"),
    "GPU node label": (
        "How are the machines with graphics cards tagged in the cluster?",
        "Write the kubectl command that lists the machines with graphics cards.",
        "GPU_node_count"),
    "sentry project slug": (
        "Under what name are our crashes tracked?",
        "Write the config line (tracker_name = ...) that files our crashes under the right name.",
        "sentry_project_region"),
    "queue visibility timeout": (
        "How long does a picked-up job stay hidden from other workers?",
        "Write the line of the worker docs that says how long a picked-up job stays hidden from other workers.",
        "queue_visibility_metric"),
    "dashboard owner": (
        "Who looks after the Grafana charts?",
        "Write the 'To:' and 'Subject:' lines of a mail to whoever looks after the Grafana charts, about a broken panel.",
        "dashboard_url"),
    "font for the docs site": (
        "Which typeface do our manual pages use?",
        "Write the CSS rule that gives the body of a new manual page the typeface we normally use.",
        "font_for_the_landing_page"),
}

TYPES = ("direct", "paraphrase", "embedded")


def question(thing: str, kind: str) -> str:
    return f"What is the {thing}?" if kind == "direct" else Q[thing][TYPES.index(kind) - 1]


def words(s: str) -> set:
    return set(re.findall(r"[a-z0-9]+", s.lower()))


def check(things) -> None:
    """No paraphrase or task shares a key word (or a word starting the same way) with its stored key."""
    for t in things:
        key = words(t) - {"for", "the", "on"}
        for text in Q[t][:2]:
            bad = [(k, w) for k in key for w in words(text) - {"for", "the", "on"}
                   if k == w or (len(k) >= 4 and len(w) >= 4 and k[:4] == w[:4]) or (len(k) == 3 and w.startswith(k))]
            assert not bad, (t, text, bad)
