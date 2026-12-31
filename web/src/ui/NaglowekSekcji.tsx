import { cn } from "./Przycisk";

export function NaglowekSekcji({ tytul, zdanie, className }: { tytul: string; zdanie?: string; className?: string }) {
  return (
    <header className={cn("mb-6", className)}>
      <h1 className="m-0 text-[20px] font-semibold">{tytul}</h1>
      {zdanie && <p className="m-0 mt-1 text-[14px] text-muted">{zdanie}</p>}
    </header>
  );
}
