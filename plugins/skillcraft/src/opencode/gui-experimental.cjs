exports.default = {
  setup(ctx) {
    const [state, update] = ctx.storage.memory('learning-notice-v1', { initial: { shown: false } });
    if (state.shown) return;
    ctx.toast.show({
      title: 'SkillCraft Learning',
      description: 'A/B is off by default. Reflect and reviews can use model quota.',
      duration: 10_000,
    });
    update((draft) => { draft.shown = true; });
  },
};
