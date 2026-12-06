declare module "markdown-it" {
  interface MarkdownItOptions {
    html?: boolean;
    linkify?: boolean;
    breaks?: boolean;
  }
  class MarkdownIt {
    constructor(options?: MarkdownItOptions);
    use(plugin: unknown, ...params: unknown[]): this;
    render(src: string): string;
  }
  export default MarkdownIt;
}

declare module "markdown-it-task-lists" {
  const plugin: unknown;
  export default plugin;
}
