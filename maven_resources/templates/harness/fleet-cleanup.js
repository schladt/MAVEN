// Inlined in the reviewed Fleet extension. The inherited pipe is private to
// this CLI invocation. Never accept a deletion command on the identity socket.
async function attachCleanup(proc, args, stillCurrent) {
  const pipe = proc.stdio?.[3];
  if (!pipe || !['recover', 'supervise'].includes(args[0])) return;
  const root = args[args.indexOf('--cwd') + 1];
  const leader = args[args.indexOf('--session') + 1];
  const uuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/;
  const sha = data => createHash('sha256').update(data).digest('hex');
  const check = ok => { if (!ok) throw Error('Unverified cleanup'); };
  const authorized = () => !pipe.destroyed && proc.exitCode === null && !proc.killed && stillCurrent();
  const privateEntry = (file, dir = false) => {
    const st = fs.lstatSync(file, {bigint:true});
    check(st.uid === BigInt(process.getuid()) && !(st.mode & 0o077n) &&
      (dir ? st.isDirectory() : st.isFile() && st.nlink === 1n));
    return st;
  };
  const receiptBytes = (file, pin) => {
    check(privateEntry(file).size <= 32n * 1024n * 1024n);
    const raw = fs.readFileSync(file, {flag:fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW});
    check(sha(raw) === pin);
    return raw;
  };
  function unchanged(plan, content) {
    const {dir, receipt, pin, doc, file, leases} = plan;
    const expected = new Map([...Object.entries(doc.native), ...Object.entries(doc.transient)]);
    const gate = path.join(dir, 'sessions', `.${path.basename(file)}.lock.os`);
    let buffer;
    function visit(p, directory) {
      const st = privateEntry(p, directory);
      const key = path.relative(dir, p) + (directory ? '/' : '');
      if (directory) {
        if (p !== dir && p !== path.join(dir, 'sessions')) {
          check(expected.get(key) === sha(JSON.stringify(['omp-artifacts-v1', String(st.dev), String(st.ino)])));
          expected.delete(key);
        }
        for (const name of fs.readdirSync(p, {withFileTypes:true})) visit(path.join(p, name.name), name.isDirectory());
      } else {
        check(expected.has(key));
        let hash;
        if (p === file) hash = sha(content);
        else if (p === gate) {
          check(st.size === 0n);
          hash = sha(`["omp-publish-gate-v1",${st.dev},${st.ino},${st.ctimeNs}]`);
        } else {
          buffer ??= Buffer.allocUnsafe(128 * 1024);
          const h = createHash('sha256');
          const fd = fs.openSync(p, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
          try {
            for (let n; (n = fs.readSync(fd, buffer, 0, buffer.length, null));) h.update(buffer.subarray(0, n));
          } finally { fs.closeSync(fd); }
          hash = h.digest('hex');
        }
        check(expected.get(key) === hash);
        expected.delete(key);
      }
      const now = privateEntry(p, directory);
      check(st.dev === now.dev && st.ino === now.ino && st.ctimeNs === now.ctimeNs);
    }
    check(fs.realpathSync(dir) === dir);
    visit(dir, true);
    check(!expected.size);
    receiptBytes(receipt, pin);
    for (const lease of leases) lease.assertHeld();
    return authorized();
  }
  let plan;
  function release() {
    const held = plan?.leases || [];
    plan = undefined;
    for (const lease of held) {
      try { lease.release(); } catch { /* CLI rechecks all leases before releasing the worker. */ }
    }
  }
  async function reserve({assignment, session, pin, nonce}) {
    if (!authorized()) return 'unavailable';
    check(!plan && uuid.test(assignment) && uuid.test(session) && session !== leader && /^[0-9a-f]{64}$/.test(pin));
    const dir = path.join(root, '.maven', 'team', assignment, session);
    const receipt = dir + '.close.json';
    check(fs.realpathSync(dir) === dir);
    privateEntry(path.dirname(dir), true);
    const doc = JSON.parse(receiptBytes(receipt, pin));
    const m = doc.manifest, file = m.session_file, ids = Object.keys(doc.sessions);
    check(doc.schema === 1 && doc.phase === 'cleanup' && !doc.review_pending && doc.approval_sha256 &&
      m.session_id === session && m.assignment_id === assignment && m.cwd === root && m.profile === profile &&
      m.fleet_launch === true && m.start_acknowledged === true && ['ready', 'incomplete'].includes(m.state) &&
      (!m.route || m.route.harness === 'omp') && m.session_dir === path.join(dir, 'sessions') &&
      path.dirname(file) === m.session_dir && file.endsWith(`_${session}.jsonl`) &&
      doc.sessions[session] === file && !ids.includes(leader) && ids.every(id => uuid.test(id)));
    // Public package exports, never an internal picker, session switch or fallback unlink.
    const sdk = await import('@oh-my-pi/pi-coding-agent').catch(() => null);
    if (typeof sdk?.FileSessionStorage?.prototype.deleteSessionWithArtifactsIf !== 'function' ||
        typeof sdk.tryAcquireSessionLease !== 'function' || typeof sdk.probeSessionLeases !== 'function') return 'unsupported';
    if (!authorized()) return 'unavailable';
    const {held, unknown} = sdk.probeSessionLeases(ids);
    if (held.length || unknown.length) return 'leased';
    plan = {dir, receipt, pin, nonce, doc, file, storage:new sdk.FileSessionStorage(), leases:[]};
    for (const id of ids) {
      const lease = sdk.tryAcquireSessionLease(id);
      if (!lease) return 'leased';
      plan.leases.push(lease);
    }
    return 'reserved';
  }
  async function respond(msg) {
    if (msg.action === 'reserve') return reserve(msg);
    check(plan && plan.nonce === msg.nonce);
    if (msg.action === 'cancel') return 'cancelled';
    check(msg.action === 'commit' && authorized());
    // The SDK checks this callback synchronously under the native publish lock.
    const removed = await plan.storage.deleteSessionWithArtifactsIf(plan.file, body => unchanged(plan, body));
    return removed ? 'removed' : 'changed';
  }
  try {
    let line = '';
    for await (const part of pipe) {
      line += part.toString('ascii');
      check(line.length <= 512);
      if (!line.endsWith('\n')) continue;
      const msg = JSON.parse(line);
      line = '';
      check(/^[0-9a-f]{32}$/.test(msg.nonce));
      let status;
      try { status = await respond(msg); }
      catch { status = 'changed'; }
      finally { if (status !== 'reserved') release(); }
      pipe.write(`${msg.nonce} ${status}\n`);
    }
  } catch { pipe.destroy(); }
  finally { release(); }
}
