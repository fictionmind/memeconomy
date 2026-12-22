"""SQLite storage. Every public method is one synchronous transaction, so
concurrent Discord events can never overwrite each other's changes."""
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    name    TEXT,
    tokens  INTEGER NOT NULL CHECK (tokens >= 0)
);
CREATE TABLE IF NOT EXISTS posts (
    message_id INTEGER PRIMARY KEY,
    author_id  INTEGER NOT NULL,
    kind       TEXT NOT NULL,              -- image / video / text
    cost       INTEGER NOT NULL,           -- what the author actually paid
    created_at INTEGER NOT NULL,
    deleted    INTEGER NOT NULL DEFAULT 0,
    files      INTEGER NOT NULL DEFAULT 1  -- images/videos in the message
);
-- Every emoji a user currently has on a message.
CREATE TABLE IF NOT EXISTS reactions (
    message_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    emoji      TEXT NOT NULL,
    PRIMARY KEY (message_id, user_id, emoji)
) WITHOUT ROWID;
-- One vote per user per meme, however many emojis they use.
CREATE TABLE IF NOT EXISTS votes (
    message_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    reward     INTEGER NOT NULL,           -- tokens given, taken back on removal
    created_at INTEGER NOT NULL,
    PRIMARY KEY (message_id, user_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS votes_time ON votes (created_at);
-- Votes that were withdrawn. If the same user reacts again, the vote returns with
-- its original date and pays only what was really taken back from the author, so
-- toggling a reaction can neither create tokens nor move old votes to this week.
CREATE TABLE IF NOT EXISTS withdrawn_votes (
    message_id INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    taken      INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (message_id, user_id)
) WITHOUT ROWID;
-- SHA-256 of each uploaded meme, to catch reposts of the same file.
CREATE TABLE IF NOT EXISTS files (
    hash       TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (hash, message_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS posts_author ON posts (author_id, created_at);
CREATE TABLE IF NOT EXISTS kek_refunds (message_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

DISCORD_EPOCH = 1420070400


def snowflake_time(message_id: int) -> int:
    return (message_id >> 22) // 1000 + DISCORD_EPOCH


def is_kek(key: str, kek_emoji: str) -> bool:
    """Emoji keys are a unicode emoji or name:id."""
    return key.split(":")[0].lower() == kek_emoji.lower()


def period_bounds(period: str, now: datetime, previous: bool = False):
    """(start, end) of the week (Mon-Sun), month or year containing `now`,
    or of the one before it. `now` must be timezone-aware."""
    day = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    if period == "week":
        start = day - timedelta(days=day.weekday())
        if previous:
            start -= timedelta(days=7)
        return start, start + timedelta(days=7)
    if period == "month":
        start = day.replace(day=1)
        if previous:
            start = (start - timedelta(days=1)).replace(day=1)
        return start, (start + timedelta(days=32)).replace(day=1)
    if period == "year":
        start = day.replace(month=1, day=1)
        if previous:
            start = start.replace(year=start.year - 1)
        return start, start.replace(year=start.year + 1)
    raise ValueError(period)


class Database:
    def __init__(self, path: str, starting_tokens: int):
        self.starting_tokens = starting_tokens
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        # Databases created before posts could hold several files.
        if "files" not in {row[1] for row in self.conn.execute("PRAGMA table_info(posts)")}:
            self.conn.execute("ALTER TABLE posts ADD COLUMN files INTEGER NOT NULL DEFAULT 1")
        if self.get_meta("tracking_since") is None:
            self.set_meta("tracking_since", str(int(time.time())))
        self.tracking_since = int(self.get_meta("tracking_since"))

    def close(self):
        self.conn.close()

    # ── Meta ───────────────────────────────────────────────────────────────
    def get_meta(self, key: str):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, key: str, value: str):
        self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def set_meta(self, key: str, value: str):
        with self.conn:
            self._set_meta(key, value)

    # ── Migration ──────────────────────────────────────────────────────────
    def import_json(self, path: str, reward: int) -> int:
        """Import the old tokens.json once. The file itself is left untouched."""
        if self.get_meta("json_imported") or not os.path.exists(path):
            return 0
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        with self.conn:
            for uid, info in data.items():
                self.conn.execute(
                    "INSERT OR REPLACE INTO users (user_id, tokens) VALUES (?, ?)",
                    (int(uid), max(0, info.get("tokens", self.starting_tokens))))
                for mid in info.get("reacted_messages", {}):
                    self.conn.execute("INSERT OR IGNORE INTO votes VALUES (?, ?, ?, ?)",
                                      (int(mid), int(uid), reward, snowflake_time(int(mid))))
                for mid in info.get("kek_refunded", []):
                    self.conn.execute("INSERT OR IGNORE INTO kek_refunds VALUES (?)", (int(mid),))
            self._set_meta("json_imported", "1")
        return len(data)

    # ── Tokens ─────────────────────────────────────────────────────────────
    def _ensure_user(self, user_id: int):
        self.conn.execute("INSERT OR IGNORE INTO users (user_id, tokens) VALUES (?, ?)",
                          (user_id, self.starting_tokens))

    def _add(self, user_id: int, amount: int):
        self._ensure_user(user_id)
        self.conn.execute("UPDATE users SET tokens = MAX(0, tokens + ?) WHERE user_id = ?",
                          (amount, user_id))

    def get_tokens(self, user_id: int) -> int:
        row = self.conn.execute("SELECT tokens FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row else self.starting_tokens

    def add_tokens(self, user_id: int, amount: int) -> int:
        with self.conn:
            self._add(user_id, amount)
        return self.get_tokens(user_id)

    def top_tokens(self, limit: int = 10):
        return self.conn.execute(
            "SELECT user_id, name, tokens FROM users ORDER BY tokens DESC, user_id LIMIT ?",
            (limit,)).fetchall()

    def top_up(self, price: int, tokens: int) -> int:
        """Give `tokens` to everyone who cannot afford `price`."""
        with self.conn:
            return self.conn.execute("UPDATE users SET tokens = ? WHERE tokens < ?",
                                     (tokens, price)).rowcount

    def weekly_reset(self, minimum: int, maximum: int) -> int:
        """Raise everyone to `minimum` and cut everyone down to `maximum`."""
        with self.conn:
            # Rewards from before the reset are gone; removing an old reaction
            # must not eat into the new balance. The votes themselves still count.
            self.conn.execute("UPDATE votes SET reward = 0")
            self.conn.execute("UPDATE withdrawn_votes SET taken = 0")
            return self.conn.execute("UPDATE users SET tokens = MIN(MAX(tokens, ?), ?)", (minimum, maximum)).rowcount

    # ── Posts ──────────────────────────────────────────────────────────────
    def charge_post(self, message_id: int, author_id: int, name: str, kind: str,
                    cost: int, created_at: int, files: int = 1, hashes=(),
                    limits: dict = None) -> str:
        """Charge the author and record the post. Returns "ok", or why it was
        refused: "limit", "weak", "repost" or "broke". `limits` (None = no limits)
        has day_start, max_per_day, max_weak and min_votes."""
        with self.conn:
            if limits:
                total, weak = self.memes_since(author_id, limits["day_start"], limits["min_votes"], message_id)
                if total + files > limits["max_per_day"]:
                    return "limit"
                if weak + files > limits["max_weak"]:
                    return "weak"
                if any(self._is_repost(h, message_id) for h in hashes):
                    return "repost"
            self._ensure_user(author_id)
            self.conn.execute("UPDATE users SET name = ? WHERE user_id = ?", (name, author_id))
            paid = self.conn.execute(
                "UPDATE users SET tokens = tokens - ? WHERE user_id = ? AND tokens >= ?",
                (cost, author_id, cost)).rowcount
            if paid:
                self._insert_post(message_id, author_id, kind, cost, created_at, files)
                # A reaction may have registered the post, as unpaid, a moment earlier.
                self.conn.execute("UPDATE posts SET cost = ? WHERE message_id = ?", (cost, message_id))
                self.conn.executemany("INSERT OR IGNORE INTO files VALUES (?, ?)",
                                      [(h, message_id) for h in hashes])
        return "ok" if paid else "broke"

    def memes_since(self, author_id: int, start: int, min_votes: int, except_id: int = 0):
        """(all, weak) images/videos posted since `start`; weak = fewer than min_votes
        so far. Deleted ones count too, otherwise deleting would reset the limit."""
        return self.conn.execute(
            """SELECT COALESCE(SUM(files), 0), COALESCE(SUM(CASE WHEN n < ? THEN files END), 0)
               FROM (SELECT files, (SELECT COUNT(*) FROM votes v WHERE v.message_id = p.message_id) AS n
                     FROM posts p
                     WHERE author_id = ? AND created_at >= ? AND kind != 'text' AND message_id != ?)""",
            (min_votes, author_id, start, except_id)).fetchone()

    def _is_repost(self, file_hash: str, message_id: int) -> bool:
        """A deleted meme may be posted again only if it never got a vote."""
        return self.conn.execute(
            """SELECT 1 FROM files f JOIN posts p USING (message_id)
               WHERE f.hash = ? AND p.message_id != ? AND (p.deleted = 0 OR EXISTS
                     (SELECT 1 FROM votes v WHERE v.message_id = p.message_id))""",
            (file_hash, message_id)).fetchone() is not None

    def _insert_post(self, *row):
        self.conn.execute(
            "INSERT OR IGNORE INTO posts (message_id, author_id, kind, cost, created_at, files)"
            " VALUES (?, ?, ?, ?, ?, ?)", row)

    def was_paid(self, created_at: int) -> bool:
        """Whether an unknown message was charged by the old, tokens.json version."""
        return created_at < self.tracking_since and self.get_meta("json_imported") is not None

    def register_old_post(self, message_id: int, author_id: int, name: str, kind: str,
                          cost: int, created_at: int, reactions, files: int = 1):
        """Record a message posted while the bot was not tracking it."""
        with self.conn:
            self._ensure_user(author_id)
            self.conn.execute("UPDATE users SET name = ? WHERE user_id = ?", (name, author_id))
            self._insert_post(message_id, author_id, kind, cost, created_at, files)
            self.conn.executemany("INSERT OR IGNORE INTO reactions VALUES (?, ?, ?)",
                                  [(message_id, uid, emoji) for uid, emoji in reactions])

    def forget_post(self, message_id: int):
        """Undo a refused message that someone reacted to before it was deleted."""
        post = self.get_post(message_id)
        if post is None:
            return
        with self.conn:
            paid = self.conn.execute("SELECT COALESCE(SUM(reward), 0) FROM votes WHERE message_id = ?",
                                     (message_id,)).fetchone()[0]
            self._add(post[0], -paid)
            for table in ("votes", "reactions", "withdrawn_votes", "posts"):
                self.conn.execute(f"DELETE FROM {table} WHERE message_id = ?", (message_id,))

    def get_post(self, message_id: int):
        """(author_id, kind, cost) or None."""
        return self.conn.execute(
            "SELECT author_id, kind, cost FROM posts WHERE message_id = ?", (message_id,)).fetchone()

    def mark_deleted(self, message_ids):
        with self.conn:
            self.conn.executemany("UPDATE posts SET deleted = 1 WHERE message_id = ?",
                                  [(m,) for m in message_ids])

    def live_posts(self, start: int, end: int):
        """IDs of posts sent in [start, end) that are not known to be deleted."""
        return {row[0] for row in self.conn.execute(
            "SELECT message_id FROM posts WHERE created_at >= ? AND created_at < ? AND deleted = 0",
            (start, end))}

    # ── Reactions ──────────────────────────────────────────────────────────
    def get_reactions(self, message_id: int):
        """{(user_id, emoji), ...}"""
        return set(self.conn.execute(
            "SELECT user_id, emoji FROM reactions WHERE message_id = ?", (message_id,)))

    def add_reaction(self, message_id: int, user_id: int, emoji: str, reward: int,
                     kek_emoji: str, kek_threshold: int, now: int = None) -> int:
        """Record a reaction and pay the author. Returns the kek refund (0 if none)."""
        author_id, kind, cost = self.get_post(message_id)
        refund = 0
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO reactions VALUES (?, ?, ?)",
                              (message_id, user_id, emoji))
            if kind != "text":
                now = int(now or time.time())
                old = self.conn.execute(
                    "SELECT taken, created_at FROM withdrawn_votes WHERE message_id = ? AND user_id = ?",
                    (message_id, user_id)).fetchone()
                if old:
                    reward, now = old
                voted = self.conn.execute(
                    "INSERT OR IGNORE INTO votes VALUES (?, ?, ?, ?)",
                    (message_id, user_id, reward, now)).rowcount
                if voted:
                    self._add(author_id, reward)
            if is_kek(emoji, kek_emoji) and cost > 0:
                keks = len({uid for uid, e in self.get_reactions(message_id) if is_kek(e, kek_emoji)})
                if keks >= kek_threshold and self.conn.execute(
                        "INSERT OR IGNORE INTO kek_refunds VALUES (?)", (message_id,)).rowcount:
                    self._add(author_id, cost)
                    refund = cost
        return refund

    def remove_reaction(self, message_id: int, user_id: int, emoji: str):
        """Forget a reaction; undo the vote when it was the user's last emoji."""
        with self.conn:
            self.conn.execute(
                "DELETE FROM reactions WHERE message_id = ? AND user_id = ? AND emoji = ?",
                (message_id, user_id, emoji))
            if self.conn.execute("SELECT 1 FROM reactions WHERE message_id = ? AND user_id = ?",
                                 (message_id, user_id)).fetchone():
                return
            vote = self.conn.execute(
                "SELECT v.reward, p.author_id, v.created_at FROM votes v JOIN posts p USING (message_id)"
                " WHERE v.message_id = ? AND v.user_id = ?", (message_id, user_id)).fetchone()
            if vote:
                self.conn.execute("DELETE FROM votes WHERE message_id = ? AND user_id = ?",
                                  (message_id, user_id))
                taken = min(vote[0], self.get_tokens(vote[1]))
                self._add(vote[1], -taken)
                self.conn.execute("INSERT OR REPLACE INTO withdrawn_votes VALUES (?, ?, ?, ?)",
                                  (message_id, user_id, taken, vote[2]))

    # ── Meme leaderboard ───────────────────────────────────────────────────
    def top_memers(self, start: datetime, end: datetime, limit: int = 10):
        """[(user_id, name, votes, memes)] for votes received in [start, end).
        Ties go to whoever needed fewer memes."""
        return self.conn.execute(
            """SELECT p.author_id, u.name, COUNT(*) AS votes, COUNT(DISTINCT p.message_id) AS memes
               FROM votes v
               JOIN posts p USING (message_id)
               LEFT JOIN users u ON u.user_id = p.author_id
               WHERE v.created_at >= ? AND v.created_at < ? AND p.deleted = 0 AND p.kind != 'text'
               GROUP BY p.author_id
               ORDER BY votes DESC, memes ASC, p.author_id
               LIMIT ?""",
            (int(start.timestamp()), int(end.timestamp()), limit)).fetchall()

    def best_meme(self, start: datetime, end: datetime):
        """(message_id, author_id, name, kind, votes) or None. Ties go to the older meme."""
        return self.conn.execute(
            """SELECT p.message_id, p.author_id, u.name, p.kind, COUNT(*) AS votes
               FROM votes v
               JOIN posts p USING (message_id)
               LEFT JOIN users u ON u.user_id = p.author_id
               WHERE v.created_at >= ? AND v.created_at < ? AND p.deleted = 0 AND p.kind != 'text'
               GROUP BY p.message_id
               ORDER BY votes DESC, p.created_at, p.message_id
               LIMIT 1""",
            (int(start.timestamp()), int(end.timestamp()))).fetchone()

    def finish_announcement(self, key: str, value: str, winner_id: int = None, bonus: int = 0):
        """Remember the announcement and pay its winner together, so never twice."""
        with self.conn:
            self._set_meta(key, value)
            if winner_id and bonus:
                self._add(winner_id, bonus)
