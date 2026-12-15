// Loaded by every Node started inside the Windows sandbox (via NODE_OPTIONS).
//
// Node resolves real paths by inspecting every parent folder from C:\ down, and
// fails outright when one is off limits, which in the sandbox they all are. Here
// we fall back to asking Windows for the real path.
// NODE_PRESERVE_SYMLINKS lets Node reach this file; the hooks below then restore
// the usual link-following module lookup (pnpm and workspaces depend on it).
'use strict';
const fs = require('fs');
const path = require('path');
const Module = require('module');
const { fileURLToPath, pathToFileURL } = require('url');

const denied = (e) => e && (e.code === 'EPERM' || e.code === 'EACCES');

// The native variants ask Windows for the answer instead of walking.
const real = fs.realpathSync.native;
const { realpathSync, realpath } = fs;
fs.realpathSync = Object.assign((p, options) => {
  try { return realpathSync(p, options); } catch (e) {
    if (denied(e)) return real(p, options);
    throw e;
  }
}, { native: real });
fs.realpath = Object.assign((p, options, cb) => {
  const done = typeof options === 'function' ? options : cb;
  const opts = typeof options === 'function' ? undefined : options;
  realpath(p, opts, (err, found) => (denied(err) ? realpath.native(p, opts, done) : done(err, found)));
}, { native: realpath.native });

// npm walks the parents itself with lstat. For a blocked parent of a folder we
// work in, answer "it's a folder" (using the stats of one we can see).
const homes = [process.cwd(), process.execPath, process.env.HOME || ''].map((p) => p.toLowerCase());
function isParent(p) {
  const full = path.resolve(String(p)).toLowerCase();
  const prefix = full.endsWith(path.sep) ? full : full + path.sep;
  return homes.some((h) => h.startsWith(prefix));
}
const { lstatSync, lstat } = fs;
const promisedLstat = fs.promises.lstat;
const aFolder = path.dirname(process.execPath);
fs.lstatSync = (p, options) => {
  try { return lstatSync(p, options); } catch (e) {
    if (denied(e) && isParent(p)) return lstatSync(aFolder, options);
    throw e;
  }
};
fs.lstat = (p, options, cb) => {
  const done = typeof options === 'function' ? options : cb;
  const opts = typeof options === 'function' ? {} : options;
  lstat(p, opts, (err, stats) =>
    (denied(err) && isParent(p) ? lstat(aFolder, opts, done) : done(err, stats)));
};
fs.promises.lstat = (p, options) => promisedLstat(p, options).catch((e) => {
  if (denied(e) && isParent(p)) return promisedLstat(aFolder, options);
  throw e;
});
Module.syncBuiltinESMExports();

const findPath = Module._findPath;
Module._findPath = function (...args) {
  const found = findPath.apply(this, args);
  return found && path.isAbsolute(found) ? real(found) : found;
};
if (Module.registerHooks) {
  Module.registerHooks({
    resolve(specifier, context, next) {
      const result = next(specifier, context);
      if (result.url && result.url.startsWith('file:')) {
        const url = new URL(result.url);
        const target = pathToFileURL(real(fileURLToPath(url)));
        result.url = target.href + url.search + url.hash;
      }
      return result;
    },
  });
}
