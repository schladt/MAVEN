"""Profile-managed copies only. Wire metadata and inventory paths never authorize unlink."""
import hashlib
import os
import stat

from .peer_revision import key, revision_id


SCHEMA = '''
CREATE TABLE IF NOT EXISTS hm_copies(doc TEXT, name TEXT, peer TEXT, dev TEXT, ino TEXT,
 PRIMARY KEY(doc,name));
CREATE INDEX IF NOT EXISTS hm_copy_name ON hm_copies(name);
CREATE TABLE IF NOT EXISTS hm_retired(name TEXT PRIMARY KEY, dev TEXT, ino TEXT);
'''


def _binding(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise ValueError('Unsafe profile copy; inspect before cleanup')
    return str(info.st_dev), str(info.st_ino)


class Bindings:
    def _bind_copy(self, doc, name, peer, info):
        if not self.db.in_transaction:
            raise ValueError('Bind only inside the guarded publication transaction')
        dev, ino = _binding(info)
        self.db.execute('INSERT INTO hm_copies(doc,name,peer,dev,ino) VALUES(?,?,?,?,?) ON CONFLICT(doc,name) DO UPDATE SET peer=excluded.peer,dev=excluded.dev,ino=excluded.ino', (doc, name, peer, dev, ino))
        self.db.execute('DELETE FROM hm_retired WHERE name=? AND dev=? AND ino=?', (name, dev, ino))

    def track_object(self, project_id, kind, record_id, digest):
        obj = self.root / 'objects' / revision_id(digest)
        self._bind_copy(key(project_id, kind, record_id), digest, None, obj.lstat())

    def bound_object(self, project_id, kind, record_id, digest, info):
        return self.db.execute('SELECT 1 FROM hm_copies WHERE doc=? AND name=? AND dev=? AND ino=?',
                               (key(project_id, kind, record_id), digest, *_binding(info))).fetchone() is not None

    def _retire_parts(self, peer):
        self._retire('peer=?', peer)

    def _retire_bytes(self, doc, *, partial_only=False):
        self._retire('doc=? AND peer IS NOT NULL' if partial_only else 'doc=?', doc)

    def _retire(self, condition, value):
        rows = self.db.execute('DELETE FROM hm_copies WHERE ' + condition + ' RETURNING name,dev,ino', (value,)).fetchall()
        for row in rows:
            if not self.db.execute('SELECT 1 FROM hm_copies WHERE name=?', (row['name'],)).fetchone():
                self.db.execute('INSERT OR IGNORE INTO hm_retired(name,dev,ino) VALUES(?,?,?)', tuple(row))
                self._cleanup_due = True

    def cleanup_pending(self):
        return self.db.execute('SELECT count(*) FROM hm_retired').fetchone()[0]

    def retry_cleanup(self):
        """Committed fences survive failed cleanup. Retry on reopen; never follow a changed binding."""
        if self.db.in_transaction:
            raise ValueError('Wait for the withdrawal to commit before cleanup')
        for name, dev, ino in self.db.execute('SELECT name,dev,ino FROM hm_retired').fetchall():
            try:
                partial = name.endswith('.part')
                revision_id(name.removesuffix('.part'))
                directory = self.root / ('partial' if partial else 'objects')
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    info = os.fstat(fd)
                    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                        continue
                    try:
                        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    except FileNotFoundError:
                        current = None
                    if current is not None:
                        if _binding(current) != (dev, ino):
                            continue
                        if not partial:
                            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), 'rb') as src:
                                if os.fstat(src.fileno()) != current or hashlib.file_digest(src, 'sha256').hexdigest() != name:
                                    continue
                    with self.transaction():
                        if not self.db.execute('SELECT 1 FROM hm_retired WHERE name=? AND dev=? AND ino=?',
                                               (name, dev, ino)).fetchone():
                            continue
                        if self.db.execute('SELECT 1 FROM hm_copies WHERE name=?', (name,)).fetchone():
                            continue
                        if current is not None:
                            after = os.stat(name, dir_fd=fd, follow_symlinks=False)
                            if _binding(after) != (dev, ino) or after.st_ctime_ns != current.st_ctime_ns:
                                continue
                            os.unlink(name, dir_fd=fd)
                        os.fsync(fd)
                        self.db.execute('DELETE FROM hm_retired WHERE name=?', (name,))
                finally:
                    os.close(fd)
            except (ValueError, OSError):
                # Keep the durable obligation. No permission to touch a replacement.
                continue
        return self.cleanup_pending()
