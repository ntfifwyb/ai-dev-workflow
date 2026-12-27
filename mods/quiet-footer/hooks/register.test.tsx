import { expect, test } from 'claude-code/testing'

const cases = [
  ['(shift+tab to cycle)', null],
  ['(shift+tab to cycle) · esc to interrupt', null],
  ['esc to interrupt · 1 shell', '1 shell'],
  ['? for shortcuts', '? for shortcuts'],
] as const

for (const [hint, want] of cases) {
  test(hint, async ($, on) => {
    let drawn: string | null = null
    on('ui.render', { component: 'PromptHint' }, ($, e) => {
      drawn = e.props.hint
      const { Text } = $.ui.resolve(e)
      return <Text>{e.props.hint}</Text>
    })
    const ui = await $.ui.mount({
      plugin: 'quiet-footer', surface: 'terminal', component: 'PromptHint',
      props: { isDraft: false, isWorking: false, hint },
    })
    expect(drawn).toEqual(want)
    await ui.unmount()
  })
}
