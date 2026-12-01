// Request batching for per-row loaders.
//
// List pages (History → Work / Projects / Courses / …) render a skills strip
// and a related-items strip on EVERY row, and each used to fetch on its own:
// two requests per row, so a few hundred rows meant hundreds of requests at
// once — enough to queue up the API's connection pool. A batcher collects
// every id asked for in the same tick and sends ONE request for all of them.

import { api } from "@/lib/api";

const MAX_IDS = 200;

type Waiter<V> = { resolve: (v: V) => void; reject: (e: unknown) => void };

/** Returns `load(id)`, which resolves to that id's entry from a single
 * batched GET `${path}${ids}` (the endpoint answers `{ [id]: V }`). Ids
 * missing from the answer resolve to `empty`. */
export function makeBatchLoader<V>(path: string, empty: V) {
  let pending = new Map<number, Waiter<V>[]>();
  let scheduled = false;

  async function flush() {
    scheduled = false;
    const batch = pending;
    pending = new Map();
    const ids = [...batch.keys()];
    for (let i = 0; i < ids.length; i += MAX_IDS) {
      const chunk = ids.slice(i, i + MAX_IDS);
      try {
        const out = await api.get<Record<string, V>>(`${path}${chunk.join(",")}`);
        for (const id of chunk) {
          for (const w of batch.get(id) ?? []) w.resolve(out[String(id)] ?? empty);
        }
      } catch (e) {
        for (const id of chunk) for (const w of batch.get(id) ?? []) w.reject(e);
      }
    }
  }

  return function load(id: number): Promise<V> {
    return new Promise<V>((resolve, reject) => {
      const list = pending.get(id) ?? [];
      list.push({ resolve, reject });
      pending.set(id, list);
      if (!scheduled) {
        scheduled = true;
        setTimeout(flush, 0);
      }
    });
  };
}

const _loaders = new Map<string, (id: number) => Promise<unknown>>();

/** One shared loader per batch endpoint. */
export function batchLoader<V>(path: string, empty: V): (id: number) => Promise<V> {
  let l = _loaders.get(path);
  if (!l) {
    l = makeBatchLoader<V>(path, empty) as (id: number) => Promise<unknown>;
    _loaders.set(path, l);
  }
  return l as (id: number) => Promise<V>;
}
