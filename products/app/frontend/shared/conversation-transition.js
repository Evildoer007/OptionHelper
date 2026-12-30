/** Own only the message surface animation; never clone conversation content. */
export function createConversationTransition(surface, { reducedMotion = () => globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches } = {}) {
  let revision = 0;
  let animation = null;
  const hidden = () => surface?.ownerDocument?.visibilityState === "hidden";
  function cancel() {
    revision += 1;
    animation?.cancel();
    animation = null;
  }
  async function exit() {
    cancel();
    const current = revision;
    if (!surface?.animate || hidden() || reducedMotion()) return true;
    const outgoing = surface.animate([{ opacity: 1 }, { opacity: 0.55 }], {
      duration: 70, easing: 'ease-out', fill: 'forwards',
    });
    animation = outgoing;
    // WebKit can suspend the animation clock when a preview covers the
    // window. A ready task must never wait indefinitely for a painted frame.
    let timer;
    const deadline = new Promise(resolve => {
      timer = setTimeout(() => {
        if (animation === outgoing) outgoing.cancel();
        resolve();
      }, 130);
    });
    try {
      await Promise.race([outgoing.finished.catch(() => {}), deadline]);
    } finally {
      clearTimeout(timer);
    }
    return revision === current;
  }
  function enter() {
    cancel();
    if (!surface?.animate || hidden() || reducedMotion()) return;
    const incoming = surface.animate([{ opacity: 0.55 }, { opacity: 1 }], {
      duration: 250, easing: 'cubic-bezier(.22, 1, .36, 1)',
    });
    animation = incoming;
    incoming.finished.catch(() => {}).finally(() => {
      if (animation === incoming) animation = null;
    });
  }
  return { exit, enter, cancel };
}
