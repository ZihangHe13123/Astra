import {
  constants,
  openSync,
  fstatSync,
  lstatSync,
  readSync,
  closeSync,
  realpathSync,
} from "node:fs";
import { dirname, basename } from "node:path";
import { parseAppshotManifest, type AppshotAttachOffer, type AppshotBrokerBinding,
  type AppshotInputOffer } from "@astra/ui-core/appshot";

/** Production reader: fixed canonical private runtime, owner-only held parent and nonblocking bounded nofollow file. */
export function readAppshotManifest(path: string): string {
  if (typeof process.getuid !== "function") throw new Error("artifact_unsafe");
  const uid = process.getuid();
  return readAppshotManifestInRuntime(
    path,
    `/private/tmp/astra-appshot-${uid}`,
    uid,
  );
}
/** Private fixture seam; production callers always use the fixed-runtime wrapper above. */
export function readAppshotManifestInRuntime(
  path: string,
  runtime: string,
  uid: number,
): string {
  if (
    dirname(path) !== runtime ||
    !/^appshot-[a-f0-9]{32}\.manifest\.json$/.test(basename(path)) ||
    realpathSync(runtime) !== runtime
  )
    throw new Error("artifact_unsafe");
  const parent = openSync(
    runtime,
    constants.O_RDONLY | constants.O_DIRECTORY | constants.O_NOFOLLOW,
  );
  let fd: number | undefined;
  try {
    const dir = fstatSync(parent, { bigint: true });
    if (
      !dir.isDirectory() ||
      dir.uid !== BigInt(uid) ||
      (dir.mode & 4095n) !== 448n
    )
      throw new Error("artifact_unsafe");
    fd = openSync(
      path,
      constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK,
    );
    const stat = fstatSync(fd, { bigint: true });
    if (
      !stat.isFile() ||
      stat.uid !== BigInt(uid) ||
      (stat.mode & 4095n) !== 384n ||
      stat.nlink !== 1n ||
      stat.size > 65536n
    )
      throw new Error("artifact_unsafe");
    const bytes = Buffer.alloc(65537);
    let n = 0,
      r = 0;
    while (
      n < bytes.length &&
      (r = readSync(fd, bytes, n, bytes.length - n, null)) > 0
    )
      n += r;
    const after = fstatSync(fd, { bigint: true }),
      named = lstatSync(path, { bigint: true }),
      namedDir = lstatSync(runtime, { bigint: true });
    if (
      n > 65536 ||
      BigInt(n) !== stat.size ||
      after.size !== stat.size ||
      after.mtimeNs !== stat.mtimeNs ||
      after.ctimeNs !== stat.ctimeNs ||
      named.mode !== stat.mode ||
      named.uid !== stat.uid ||
      named.nlink !== stat.nlink ||
      named.dev !== stat.dev ||
      named.ino !== stat.ino ||
      namedDir.dev !== dir.dev ||
      namedDir.ino !== dir.ino ||
      namedDir.mode !== dir.mode ||
      namedDir.uid !== dir.uid
    )
      throw new Error("artifact_unsafe");
    return new TextDecoder("utf-8", { fatal: true }).decode(
      bytes.subarray(0, n),
    );
  } finally {
    if (fd !== undefined) closeSync(fd);
    closeSync(parent);
  }
}
export type AppshotManifestReader = (path: string) => string;
export function validateAppshotOffer(
  offer: AppshotAttachOffer,
  binding: AppshotBrokerBinding,
  reader: AppshotManifestReader = readAppshotManifest,
): AppshotInputOffer {
  const m = parseAppshotManifest(reader(offer.manifest_path));
  if (
    offer.broker_id !== binding.instance_id ||
    offer.session_id !== binding.session_id ||
    Object.keys(binding).some(
      (k) =>
        m.broker[k as keyof AppshotBrokerBinding] !==
        binding[k as keyof AppshotBrokerBinding],
    ) ||
    basename(offer.manifest_path) !== `appshot-${m.token}.manifest.json`
  )
    throw new Error("artifact_unsafe");
  return {
    requestId: offer.request_id,
    manifestPath: offer.manifest_path,
    appLabel: m.source.app_label,
    windowTitle: m.source.window_title,
    ...(m.ax.coverage === "unavailable" ? { screenshotOnly: true } : {}),
    binding: { ...binding },
  };
}
