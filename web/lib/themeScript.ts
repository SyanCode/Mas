/**
 * The theme keys and the script applying them before the first paint. Not a client module on purpose: the root
 * layout puts the script in <head>, and a client reference there made hydration wait inside <head> whenever its
 * chunk came late, after which React matched the page against the wrong nodes (error #418).
 */

export const STYLE_KEY = "mas-style";
export const MODE_KEY = "mas-theme";  // the dark / light / system choice, kept under its historical name

/** Runs before the first paint (layout.tsx) so the page never flashes another theme. */
export const themeScript = `try{var s=localStorage.getItem("${STYLE_KEY}")||"studio";var f={terminal:"dark"}[s];var t=f||localStorage.getItem("${MODE_KEY}")||"dark";var d=t==="dark"||(t==="system"&&matchMedia("(prefers-color-scheme: dark)").matches);var e=document.documentElement;e.classList.toggle("dark",d);e.dataset.style=s}catch(e){}`;
