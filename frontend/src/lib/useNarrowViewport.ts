import { useEffect, useState } from "react";

export function isNarrowViewport() {
  return window.innerWidth < 768;
}

export function useNarrowViewport() {
  const [narrow, setNarrow] = useState(isNarrowViewport);
  useEffect(() => {
    const update = () => setNarrow(isNarrowViewport());
    window.addEventListener("resize", update);
    return () => window.removeEventListener("resize", update);
  }, []);
  return narrow;
}
