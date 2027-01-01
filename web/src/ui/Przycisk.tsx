// Przycisk we wzorcu shadcn/ui (cva + cn); hierarchia: glowny, drugorzedny, tekstowy.
import { cva, type VariantProps } from "class-variance-authority";
import { clsx, type ClassValue } from "clsx";
import type { ComponentProps } from "react";
import { twMerge } from "tailwind-merge";

export const cn = (...klasy: ClassValue[]) => twMerge(clsx(klasy));

const warianty = cva(
  "cursor-pointer rounded-control border border-solid px-5 py-[11px] font-sans text-[14px] font-medium max-md:rounded-[8px] " +
    "disabled:cursor-default disabled:border-transparent disabled:bg-disabled-bg disabled:text-skipped",
  {
    variants: {
      wariant: {
        glowny: "border-transparent bg-accent text-on-accent max-md:min-h-[46px] max-md:text-[15px]",
        drugorzedny: "border-control-line bg-panel text-ink",
        tekstowy: "border-transparent bg-transparent text-muted",
      },
    },
    defaultVariants: { wariant: "glowny" },
  },
);

export function Przycisk({ wariant, className, ...reszta }: ComponentProps<"button"> & VariantProps<typeof warianty>) {
  return <button type="button" className={cn(warianty({ wariant }), className)} {...reszta} />;
}
