/**
 * The files the performance tests send: written once per machine from a fixed seed (the same bytes every run, so the
 * SHA-256 of the large file is computed once), kept in PERF_WORK_DIR (default: ~/.cache/dcs-perf, on disk: /tmp is
 * often a RAM disk, and the large file is 2 GiB).
 */
import { createHash } from "node:crypto";
import { createReadStream, createWriteStream, existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { once } from "node:events";
import { finished } from "node:stream/promises";

export const WORK_DIR = process.env.PERF_WORK_DIR ?? join(homedir(), ".cache", "dcs-perf");

const FIRST = ["Asha", "Ravi", "Priya", "Arjun", "Meera", "Kabir", "Sana", "Vikram", "Neha", "Rohan", "Isha", "Dev"];
const LAST = ["Rao", "Sharma", "Iyer", "Khan", "Patel", "Menon", "Gupta", "Singh", "Das", "Nair", "Joshi", "Bose"];
const CITIES = ["Mumbai", "Delhi", "Bengaluru", "Chennai", "Kolkata", "Pune", "Hyderabad", "Jaipur", "Kochi", "Indore"];
const CHANNELS = ["web", "store", "marketplace", "whatsapp"];
const STATUSES = ["paid", "paid", "paid", "pending", "refunded", "cancelled"];
const WORDS = (
  "order delivery late refund customer called again about the parcel which arrived damaged and the box was open " +
  "please arrange a replacement before the weekend since the gift is for a wedding thanks for the quick reply " +
  "payment was taken twice on the card statement kindly check and reverse the extra charge store manager agreed"
).split(" ");

/** mulberry32: a small seeded generator, so every machine writes the same bytes. */
function random(seed: number): () => number {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function day(index: number): string {
  return new Date(Date.UTC(2024, 0, 1) + (index % 730) * 86_400_000).toISOString().slice(0, 10);
}

/** Write `lines()` to `path` in 1 MiB pieces (once: an existing file is kept). */
async function writeOnce(path: string, lines: () => Generator<string>): Promise<string> {
  mkdirSync(WORK_DIR, { recursive: true });
  if (existsSync(path)) return path;
  const partial = `${path}.partial`;
  const out = createWriteStream(partial);
  let chunk = "";
  for (const line of lines()) {
    chunk += line;
    if (chunk.length >= 1 << 20) {
      if (!out.write(chunk)) await once(out, "drain");
      chunk = "";
    }
  }
  out.end(chunk);
  await finished(out);
  renameSync(partial, path);
  return path;
}

/** Orders as a shop exports them: 10 columns, quoted names with commas, about 85 bytes a row. */
export function ordersCsv(rows: number): Promise<string> {
  return writeOnce(join(WORK_DIR, `orders-${rows}.csv`), function* () {
    const next = random(42);
    const pick = <T>(list: T[]): T => list[Math.floor(next() * list.length)] as T;
    yield "order_id,order_date,customer,city,sku,quantity,unit_price,total,channel,status\n";
    for (let i = 1; i <= rows; i++) {
      const quantity = 1 + Math.floor(next() * 12);
      const price = (49 + Math.floor(next() * 495_000) / 100).toFixed(2);
      const total = ((quantity * Math.round(Number(price) * 100)) / 100).toFixed(2);
      const customer = next() < 0.2 ? `"${pick(LAST)}, ${pick(FIRST)}"` : `${pick(FIRST)} ${pick(LAST)}`;
      const sku = `SKU-${String(10_000 + Math.floor(next() * 90_000))}`;
      yield `${i},${day(i)},${customer},${pick(CITIES)},${sku},${quantity},${price},${total},${pick(CHANNELS)},${pick(STATUSES)}\n`;
    }
  });
}

/** Support tickets with long free-text bodies (about 1 KB a row) until the file holds at least `bytes`. */
export function ticketsCsv(bytes: number): Promise<string> {
  return writeOnce(join(WORK_DIR, `tickets-${bytes}.csv`), function* () {
    const next = random(7);
    const pick = <T>(list: T[]): T => list[Math.floor(next() * list.length)] as T;
    let written = 0;
    const header = "ticket_id,opened_on,customer,city,subject,body\n";
    written += header.length;
    yield header;
    for (let i = 1; written < bytes; i++) {
      const words = Array.from({ length: 150 + Math.floor(next() * 40) }, () => pick(WORDS));
      words[Math.floor(next() * words.length)] += ","; // a comma inside the text: the field is quoted
      const subject = `${pick(WORDS)} ${pick(WORDS)} ${pick(WORDS)}`;
      const line = `T-${i},${day(i)},${pick(FIRST)} ${pick(LAST)},${pick(CITIES)},${subject},"${words.join(" ")}"\n`;
      written += line.length; // ASCII: characters are bytes
      yield line;
    }
  });
}

/** SHA-256 of a file, kept beside it after the first time. */
export async function sha256(path: string): Promise<string> {
  const cached = `${path}.sha256`;
  if (existsSync(cached)) return readFileSync(cached, "utf8").trim();
  const hash = createHash("sha256");
  for await (const piece of createReadStream(path)) hash.update(piece as Buffer);
  const digest = hash.digest("hex");
  writeFileSync(cached, `${digest}\n`);
  return digest;
}
