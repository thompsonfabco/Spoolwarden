// Spoolwarden shared components entrypoint: re-exports ES modules and assigns globalThis.SW for classic callers.
import {
  HubError,
  announce,
  api,
  configure,
  doubtTrust,
  errText,
  guard,
  h,
  heldGrant,
  icon,
  isHeldGrant,
  isUnconfirmed,
  lock,
  phone,
  profile,
  setLock,
  setCodeOff,
  setting,
  shape,
  t,
  uid,
  unconfirmedText,
} from "./components-core.js";
import {
  appearanceMenu,
  banner,
  btn,
  busy,
  copy,
  disable,
  empty,
  errorState,
  iconBtn,
  idle,
  loading,
  menu,
  paint,
  progress,
  result,
  setAppearance,
  setLangCookie,
  setLook,
  setProgress,
  spinner,
  status,
  swatch,
  themePicker,
  toast,
  tooltip,
} from "./components-render.js";
import { check, field, fieldError, formGroup, segmented, toggle } from "./components-forms.js";
import { ask, leaveAsk, modal, openModal, sheet } from "./components-modal.js";
import { closeDetail, collection, openDetail, pager } from "./components-collection.js";
import { shell } from "./components-shell.js";

export * from "./constants.js";
export {
  t, h, icon, shape, uid, profile, announce, configure, setting, api, HubError, errText, isUnconfirmed, unconfirmedText, guard, lock, setLock, setCodeOff, heldGrant, isHeldGrant, doubtTrust,
  status, spinner, tooltip, btn, iconBtn, busy, idle, disable, result, toast, ask, sheet, openModal, modal,
  leaveAsk, setAppearance, setLook, setLangCookie, themePicker, appearanceMenu, menu, field, fieldError, check, toggle, segmented, formGroup,
  collection, pager, openDetail, closeDetail, copy, swatch, paint, progress, setProgress, banner, empty, errorState, loading, shell, phone,
};

export const SW = Object.freeze({
  t, h, icon, shape, uid, profile, announce, configure, setting, api, HubError, errText, isUnconfirmed, unconfirmedText, guard, lock, setLock, setCodeOff, heldGrant, isHeldGrant, doubtTrust,
  status, spinner, tooltip, btn, iconBtn, busy, idle, disable, result, toast, ask, sheet, openModal, modal,
  leaveAsk, setAppearance, setLook, setLangCookie, themePicker, appearanceMenu, menu, field, fieldError, check, toggle, segmented, formGroup,
  collection, pager, openDetail, closeDetail, copy, swatch, paint, progress, setProgress, banner, empty, errorState, loading, shell, phone,
});

globalThis.SW = SW;
export default SW;
