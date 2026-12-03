import { useEffect, useRef, useMemo, useState } from "react";
import type { Dataset, QueryMeta, Tile } from "../api";
import { NUMERIC, defaultFormat, fmt, labelOf } from "../format";
import { IconSearch, IconSort, IconX } from "../Icons";

// Search icon for a table tile's header: expands into a small input in place, so the table
// keeps its space. Esc or the clear button empties it and folds it back to the icon.
export function TableSearch({ value, onChange, label }: { value: string; onChange: (v: string) => void; label: string }) {
  const [open, setOpen] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => { if (open) input.current?.focus(); }, [open]);
  const close = () => { onChange(""); setOpen(false); };
  if (!open && !value) {
    return (
      <button className="icon-btn sm reveal" onClick={() => setOpen(true)} aria-label={`Search ${label}`} title="Search rows">
        <IconSearch />
      </button>
    );
  }
  return (
    <label className="table-search">
      <IconSearch />
      <input ref={input} type="search" value={value} placeholder="Search rows" aria-label={`Search ${label}`}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => { if (e.key === "Escape") close(); }}
        onBlur={() => { if (!value) setOpen(false); }} />
      <button className="icon-btn sm" onMouseDown={(e) => e.preventDefault()} onClick={close} aria-label="Clear search" title="Clear">
        <IconX />
      </button>
    </label>
  );
}

export function TableTile({ tile, query, data, search = "" }: { tile: Tile; query: QueryMeta; data: Dataset; search?: string }) {
  const cols = tile.columns ?? Object.keys(query.columns);
  const [sort, setSort] = useState<{ col: string; dir: 1 | -1 } | null>(null);
  const fmtOf = (c: string) => tile.formats?.[c] ?? query.formats[c] ?? defaultFormat(query.columns[c]);
  // A row matches when every word of the search appears in one of its shown cells, raw or as displayed.
  const matched = useMemo(() => {
    const words = search.toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return data.rows;
    return data.rows.filter((r) => {
      const text = cols.map((c) => `${r[c] ?? ""} ${fmt(r[c], fmtOf(c))}`).join(" ").toLowerCase();
      return words.every((w) => text.includes(w));
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data.rows, search, cols.join(), tile.formats, query.formats]);
  const rows = useMemo(() => {
    if (!sort) return matched;
    const numeric = NUMERIC.has(query.columns[sort.col]);
    return [...matched].sort((a, b) => {
      const x = a[sort.col], y = b[sort.col];
      if (x == null) return 1;
      if (y == null) return -1;
      return (numeric ? Number(x) - Number(y) : String(x).localeCompare(String(y))) * sort.dir;
    });
  }, [matched, sort, query.columns]);

  const onSort = (c: string) => setSort((s) => (s?.col === c ? (s.dir === -1 ? null : { col: c, dir: -1 }) : { col: c, dir: 1 }));

  if (data.rows.length === 0) return <div className="tile-empty">No rows for this range</div>;
  if (rows.length === 0) return <div className="tile-empty">No rows match “{search.trim()}”</div>;
  const count = (n: number) => n.toLocaleString();
  const shown = search.trim() ? `${count(rows.length)} of ` : "";
  return (
    <div className="table-tile">
    <div className="table-wrap">
      <table className="dense">
        <thead>
          <tr>
            {cols.map((c) => (
              <th key={c} className={NUMERIC.has(query.columns[c]) ? "num" : ""} aria-sort={sort?.col === c ? (sort.dir === 1 ? "ascending" : "descending") : "none"}>
                {/* Chrome drops button content from table headers repeated on printed pages */}
                <span className="print-only th-print">{labelOf(query, c)}</span>
                <button className="th-btn" onClick={() => onSort(c)}>
                  {labelOf(query, c)}
                  <IconSort dir={sort?.col === c ? sort.dir : 0} className={sort?.col === c ? "sort-on" : "sort-off"} />
                </button>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              {cols.map((c) => {
                const f = fmtOf(c);
                return <td key={c} className={NUMERIC.has(query.columns[c]) ? "num" : ""} title={String(r[c] ?? "")}>{fmt(r[c], f)}</td>;
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
      <div className="table-foot">
        {shown}{data.truncated ? `first ${count(data.rows.length)} of ${count(data.total_rows)} rows · row cap` : `${count(data.rows.length)} rows`}
      </div>
    </div>
  );
}
