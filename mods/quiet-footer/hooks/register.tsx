import type { Register } from 'claude-code'

// The engine draws the permission mode itself, outside `hint`; a mod can't hide it.
const quiet = (hint: string) =>
  hint
    .replace(/\s*\(shift\+tab to cycle\)/i, '')
    .split('·')
    .map(part => part.trim())
    .filter(part => part && !/^esc to interrupt$/i.test(part))
    .join(' · ')

export const register: Register = on => {
  on('ui.render', { component: 'PromptHint' }, ($, e, next) => {
    const hint = quiet(e.props.hint)
    // Untouched lines keep the engine's live pills.
    if (!hint && e.props.hint) {
      const { Box } = $.ui.resolve(e)
      return <Box />
    }
    return /shift\+tab to cycle|esc to interrupt/i.test(e.props.hint)
      ? next({ ...e, props: { ...e.props, hint } })
      : next(e)
  })
}
