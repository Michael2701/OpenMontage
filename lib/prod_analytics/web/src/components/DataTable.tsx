import { t } from "../i18n";
import { Fragment, ReactNode, useMemo, useState } from "react";
import {
  ColumnDef, flexRender, getCoreRowModel, getFilteredRowModel, getSortedRowModel, SortingState, useReactTable,
  VisibilityState, getExpandedRowModel, getPaginationRowModel, PaginationState, Row,
} from "@tanstack/react-table";

export type Col<T> = ColumnDef<T, any> & { meta?: { num?: boolean; wrap?: boolean; foot?: (rows: T[]) => ReactNode } };

/** Sortable, searchable table with optional column chooser, pagination, totals row and expandable rows.
 *  Totals are computed over ALL filtered rows, not only the visible page. */
export function DataTable<T>({
  data, columns, search = false, initialSort, columnChooser = false, expand, empty = t("c.no_data"), dense = false, maxHeight,
  pageSize, toolbar,
}: {
  data: T[]; columns: Col<T>[]; search?: boolean; initialSort?: SortingState; columnChooser?: boolean;
  expand?: (row: T) => ReactNode; empty?: string; dense?: boolean; maxHeight?: number; pageSize?: number; toolbar?: ReactNode;
}) {
  const [pagination, setPagination] = useState<PaginationState>({ pageIndex: 0, pageSize: pageSize ?? 1_000_000 });
  const [sorting, setSorting] = useState<SortingState>(initialSort ?? []);
  const [filter, setFilter] = useState("");
  const [visibility, setVisibility] = useState<VisibilityState>({});
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const table = useReactTable({
    data, columns, state: { sorting, globalFilter: filter, columnVisibility: visibility, pagination },
    onSortingChange: setSorting, onGlobalFilterChange: setFilter, onColumnVisibilityChange: setVisibility,
    onPaginationChange: setPagination, getPaginationRowModel: getPaginationRowModel(), autoResetPageIndex: true,
    getCoreRowModel: getCoreRowModel(), getSortedRowModel: getSortedRowModel(), getFilteredRowModel: getFilteredRowModel(),
    getExpandedRowModel: getExpandedRowModel(), globalFilterFn: "includesString",
  });
  const rows = table.getRowModel().rows;
  const allRows = table.getPrePaginationRowModel().rows;
  const hasFoot = useMemo(() => columns.some((c) => c.meta?.foot), [columns]);
  const [showCols, setShowCols] = useState(false);
  const toggle = (r: Row<T>) => setOpen((o) => ({ ...o, [r.id]: !o[r.id] }));

  return (
    <div className="dt">
      {(search || columnChooser || toolbar) && (
        <div className="dt-tools">
          {search && <input className="search" placeholder={t("c.search")} value={filter} onChange={(e) => setFilter(e.target.value)} />}
          {toolbar}
          <span className="dt-count">{t("c.rows", { n: allRows.length })}</span>
          {columnChooser && (
            <div className="cols">
              <button className="btn ghost" onClick={() => setShowCols((s) => !s)}>{t("c.columns")} ▾</button>
              {showCols && (
                <div className="cols-menu" onMouseLeave={() => setShowCols(false)}>
                  {table.getAllLeafColumns().map((c) => (
                    <label key={c.id}><input type="checkbox" checked={c.getIsVisible()} onChange={c.getToggleVisibilityHandler()} />
                      {typeof c.columnDef.header === "string" ? c.columnDef.header : c.id}</label>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
      <div className="tbl" style={maxHeight ? { maxHeight } : undefined}>
        <table className={dense ? "dense" : ""}>
          <thead>
            {table.getHeaderGroups().map((hg) => (
              <tr key={hg.id}>
                {expand && <th className="x" />}
                {hg.headers.map((h) => {
                  const m = (h.column.columnDef as Col<T>).meta;
                  const s = h.column.getIsSorted();
                  return (
                    <th key={h.id} className={`${m?.num ? "n" : ""} ${h.column.getCanSort() ? "sortable" : ""}`}
                      onClick={h.column.getToggleSortingHandler()}>
                      {flexRender(h.column.columnDef.header, h.getContext())}
                      <span className="sort">{s === "asc" ? "▲" : s === "desc" ? "▼" : ""}</span>
                    </th>
                  );
                })}
              </tr>
            ))}
          </thead>
          <tbody>
            {rows.length === 0 && (
              <tr><td className="empty" colSpan={columns.length + (expand ? 1 : 0)}>{empty}</td></tr>
            )}
            {rows.map((r) => (
              <Fragment key={r.id}>
                <tr className={expand ? "clickable" : ""} onClick={expand ? () => toggle(r) : undefined}>
                  {expand && <td className="x">{open[r.id] ? "▾" : "▸"}</td>}
                  {r.getVisibleCells().map((c) => {
                    const m = (c.column.columnDef as Col<T>).meta;
                    return <td key={c.id} className={`${m?.num ? "n" : ""} ${m?.wrap ? "wrap" : ""}`}>{flexRender(c.column.columnDef.cell, c.getContext())}</td>;
                  })}
                </tr>
                {expand && open[r.id] && (
                  <tr className="expanded"><td colSpan={r.getVisibleCells().length + 1}>{expand(r.original)}</td></tr>
                )}
              </Fragment>
            ))}
          </tbody>
          {hasFoot && (
            <tfoot>
              <tr>
                {expand && <td />}
                {table.getVisibleLeafColumns().map((c) => {
                  const m = (c.columnDef as Col<T>).meta;
                  return <td key={c.id} className={m?.num ? "n" : ""}>{m?.foot ? m.foot(allRows.map((x) => x.original)) : ""}</td>;
                })}
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      {pageSize && allRows.length > pagination.pageSize && <Pager table={table} total={allRows.length} />}
    </div>
  );
}

function Pager<T>({ table, total }: { table: ReturnType<typeof useReactTable<T>>; total: number }) {
  const { pageIndex, pageSize } = table.getState().pagination;
  const pages = table.getPageCount();
  const from = pageIndex * pageSize + 1, to = Math.min(total, (pageIndex + 1) * pageSize);
  const near = Array.from({ length: pages }, (_, i) => i).filter((i) => i === 0 || i === pages - 1 || Math.abs(i - pageIndex) <= 2);
  return (
    <div className="pager">
      <span className="dt-count">{t("c.range", { from, to, total })}</span>
      <div className="pages">
        <button className="btn ghost" disabled={!table.getCanPreviousPage()} onClick={() => table.previousPage()}>←</button>
        {near.map((i, k) => (
          <span key={i}>
            {k > 0 && i - near[k - 1] > 1 && <span className="gap">…</span>}
            <button className={`btn ghost ${i === pageIndex ? "on" : ""}`} onClick={() => table.setPageIndex(i)}>{i + 1}</button>
          </span>
        ))}
        <button className="btn ghost" disabled={!table.getCanNextPage()} onClick={() => table.nextPage()}>→</button>
      </div>
      <select className="search" style={{ minWidth: 0 }} value={pageSize} onChange={(e) => table.setPageSize(Number(e.target.value))}>
        {[25, 50, 100, 250].map((n) => <option key={n} value={n}>{t("c.per_page", { n })}</option>)}
      </select>
    </div>
  );
}

export const sum = <T,>(rows: T[], f: (r: T) => number | null | undefined) => rows.reduce((a, r) => a + (f(r) ?? 0), 0);
