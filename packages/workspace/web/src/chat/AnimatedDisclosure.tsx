import { useLayoutEffect, useRef, useState, type ReactNode } from "react";

export function AnimatedDisclosure({ expanded, children }: { expanded: boolean; children: ReactNode }) {
  const [present, setPresent] = useState(expanded);
  const elementRef = useRef<HTMLDivElement>(null);
  const previousExpanded = useRef(expanded);
  const animationRef = useRef<Animation | null>(null);
  if (expanded && !present) setPresent(true);

  useLayoutEffect(() => {
    const element = elementRef.current;
    if (!element) { setPresent(expanded); return; }
    if (previousExpanded.current === expanded) return;
    previousExpanded.current = expanded;
    const previous = animationRef.current;
    const height = previous ? element.getBoundingClientRect().height : expanded ? 0 : element.scrollHeight;
    const opacity = previous ? getComputedStyle(element).opacity : expanded ? "0" : "1";
    previous?.cancel();
    const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
    const finish = () => {
      const completedAnimation = animationRef.current;
      animationRef.current = null;
      if (!expanded) element.hidden = true;
      setPresent(expanded);
      completedAnimation?.cancel();
    };
    if (preference.matches) { finish(); return; }
    let targetHeight = 0;
    if (expanded) {
      element.style.setProperty("--disclosure-content-visibility", "visible");
      try { targetHeight = element.scrollHeight; }
      finally { element.style.removeProperty("--disclosure-content-visibility"); }
    }
    const animation = element.animate([
      { height: `${height}px`, opacity },
      { height: `${targetHeight}px`, opacity: expanded ? 1 : 0 },
    ], { duration: 180, easing: "cubic-bezier(0.2, 0, 0, 1)", fill: "both" });
    animationRef.current = animation;
    void animation.finished.then(() => {
      if (animationRef.current === animation) finish();
    }, () => {});
    const reduce = () => { if (preference.matches) animation.finish(); };
    preference.addEventListener("change", reduce);
    return () => { preference.removeEventListener("change", reduce); };
  }, [expanded]);

  useLayoutEffect(() => () => {
    if (animationRef.current) {
      animationRef.current.cancel();
      animationRef.current = null;
    }
  }, []);

  return <div className="chatDisclosure" ref={elementRef} inert={!expanded} aria-hidden={!expanded}
    hidden={!present}>{present ? children : null}</div>;
}
