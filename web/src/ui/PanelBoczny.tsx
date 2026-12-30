import { useEffect, useId, useRef, type ReactNode } from "react";
import { Przycisk } from "./Przycisk";

// Natywny <dialog>: showModal daje zamykanie Escapem, uwiezienie fokusa i powrot fokusa.
export function PanelBoczny({ otwarty, tytul, onZamknij, children }: { otwarty: boolean; tytul: string; onZamknij: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  const idTytulu = useId();
  useEffect(() => {
    const d = ref.current!;
    if (otwarty && !d.open) d.showModal();
    else if (!otwarty && d.open) d.close();
  }, [otwarty]);
  return (
    <dialog
      ref={ref}
      aria-labelledby={idTytulu}
      onClose={onZamknij}
      className="my-0 mr-0 ml-auto box-border h-dvh max-h-none w-[340px] max-w-full border-0 border-l border-solid border-line bg-panel p-6 text-ink"
    >
      <h2 id={idTytulu} className="m-0 mb-4 text-[16px] font-semibold">
        {tytul}
      </h2>
      {children}
      <Przycisk wariant="tekstowy" className="mt-4 -ml-2 px-2" onClick={onZamknij}>
        Zamknij
      </Przycisk>
    </dialog>
  );
}
