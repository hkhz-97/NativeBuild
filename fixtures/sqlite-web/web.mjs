import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { canEdit } from "./app.js";

const read = file => readFileSync(new URL(file, import.meta.url), "utf8");
const script = read("shelf.js");
const hash = createHash("sha256").update(script).digest("hex").slice(0, 12);
const bundle = `/assets/shelf.${hash}.js`;
const page = read("index.html").replace("{{bundle}}", bundle);
const cover = read("cover.svg");
const title = "Low Water";

export function createApp(db) {
  // The runner verifies ownership before the first POST. Defer even schema creation.
  const ready = db.prepare("SELECT 1 FROM sqlite_schema WHERE name = 'books'");
  return async (req, res) => {
    const send = (status, text, type = "text/plain") => {
      res.writeHead(status, { "content-type": type + "; charset=utf-8" });
      res.end(text);
    };
    const editor = canEdit(req.headers["x-role"]);
    const path = req.url;
    try {
      if (req.method === "GET") {
        if (path === "/") return send(200, page, "text/html");
        if (path === bundle) return send(200, script, "text/javascript");
        if (path === "/cover.svg") return send(200, cover, "image/svg+xml");
        if (path === "/editor") return editor ? send(200, "Edit shelf") : send(403, "Read only");
        if (path === "/books/1" && ready.get()) {
          const book = db.prepare("SELECT title FROM books WHERE id = 1 AND published = 1").get();
          if (book) return send(200, book.title);
        }
      }
      if (req.method === "POST") {
        if (!editor) return send(403, "Read only");
        let body = "";
        for await (const chunk of req) {
          body += chunk;
          if (body.length > 1024) return send(413, "Too large");
        }
        if (path === "/books") {
          if (JSON.parse(body)?.title !== title) return send(400, "Invalid title");
          db.exec("CREATE TABLE IF NOT EXISTS books (id INTEGER PRIMARY KEY, title TEXT, published INTEGER DEFAULT 0)");
          db.prepare("INSERT INTO books (title) VALUES (?)").run(title);
          return send(201, "Draft saved");
        }
        if (path === "/books/1/publish" && ready.get()) {
          const result = db.prepare("UPDATE books SET published = 1 WHERE id = 1 AND published = 0").run();
          return result.changes ? send(200, "Published") : send(409, "No draft");
        }
      }
      send(404, "Not found");
    } catch (error) {
      if (error instanceof SyntaxError) return send(400, "Invalid JSON");
      send(500, "Request failed");
    }
  };
}

export async function journey({ request, db }) {
  const post = async (path, role, body, status, text) => {
    const result = await request(path, { method: "POST", role, body });
    assert.equal(result.status, status, `${role} POST ${path}`);
    assert.equal(result.text, text);
  };
  await post("/books", "reader", { title }, 403, "Read only");
  await post("/books", "editor", { title }, 201, "Draft saved");
  assert.equal(db.prepare("SELECT published FROM books WHERE id = 1").get()?.published, 0);
  await post("/books/1/publish", "editor", {}, 200, "Published");
  const rows = db.prepare("SELECT id, title, published FROM books ORDER BY id").all();
  assert.deepEqual(rows.map(row => ({ ...row })), [{ id: 1, title, published: 1 }]);
  return { books: rows.length, published: rows[0].published };
}

export function routes(db) {
  const book = db.prepare("SELECT id FROM books WHERE published = 1").get();
  return [
    { path: "/", role: "reader", status: 200, contains: bundle },
    { path: bundle, role: "reader", status: 200, contains: "addEventListener" },
    { path: "/cover.svg", role: "reader", status: 200, contains: "<svg" },
    { path: `/books/${book.id}`, role: "reader", status: 200, contains: title },
    { path: "/editor", role: "reader", status: 403, contains: "Read only" },
    { path: "/editor", role: "editor", status: 200, contains: "Edit shelf" },
  ];
}
