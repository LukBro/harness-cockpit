// Status niesie ksztalt i etykiete, nie sam kolor.
const KSZTALTY = {
  ok: "rounded-full bg-ok",
  fail: "bg-fail",
  wait: "box-border rounded-full border-2 border-solid border-wait",
  skipped: "!h-0.5 bg-skipped",
  nigdy: "rounded-full bg-never",
};

export function ZnacznikStatusu({ status, etykieta }: { status: keyof typeof KSZTALTY; etykieta: string }) {
  return (
    <span className="inline-flex items-center gap-2.5 text-[13px] text-muted">
      <span aria-hidden="true" data-ksztalt={status} className={`inline-block h-2 w-2 flex-none ${KSZTALTY[status]}`} />
      {etykieta}
    </span>
  );
}
