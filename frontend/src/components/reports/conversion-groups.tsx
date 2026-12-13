import type { ConversionGroup } from "@/types/commercial";

export function ConversionGroups({ title, groups }: { title: string; groups: ConversionGroup[] }) {
  return <div className="space-y-1">
    <h3 className="text-sm font-medium">{title}</h3>
    {!groups.length && <p className="text-xs text-muted">Nenhum fechamento registrado neste grupo.</p>}
    {groups.map((group) => <div key={group.id ?? group.label} className="flex flex-wrap justify-between gap-1 text-sm">
      <span className="min-w-0 break-all">{group.label}</span>
      <span className="tabular-nums text-muted">{group.won} ganhos · {group.lost} perdidos</span>
    </div>)}
  </div>;
}
