import type { ReactNode } from "react";

export function BelkaGorna({ children }: { children: ReactNode }) {
  return (
    // Telefon: komunikaty (<p>) w osobnym wierszu pod listami, inaczej sciskaja je do zera.
    <div
      data-testid="belka-gorna"
      className="box-border flex min-h-[60px] items-center gap-2.5 border-0 border-b border-solid border-line bg-panel px-4 text-[14px] md:h-[60px] md:px-7 max-md:flex-wrap max-md:py-2 max-md:[&>p]:order-last max-md:[&>p]:basis-full"
    >
      {children}
    </div>
  );
}
