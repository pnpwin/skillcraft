export default {
  id: 'skillcraft',
  async setup(ctx) {
    const [state, update] = ctx.storage.store('learning-notice-v1', { initial: { shown: false } });
    if (state.shown) return;
    ctx.ui.toast.show({
      title: 'SkillCraft Learning',
      message: 'A/B is off by default. Reflect and reviews can use model quota.',
      variant: 'info',
      duration: 10_000,
    });
    await update((draft) => { draft.shown = true; });
  },
};
