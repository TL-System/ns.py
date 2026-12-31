/**
 * A diagram of `docs/figures`, 700 wide. `src` is its light file; the file for the dark
 * theme has `-dark` in its name. A lazy image that is hidden is not loaded.
 */
export function Figure({ src, alt, height }: { src: string; alt: string; height: number }) {
  const both = { width: 700, height, loading: 'lazy' } as const;
  const look = 'mx-auto w-full max-w-[38rem]';

  return (
    <>
      <img src={src} alt={alt} className={`${look} dark:hidden`} {...both} />
      <img
        src={src.replace('.svg', '-dark.svg')}
        alt={alt}
        className={`${look} hidden dark:block`}
        {...both}
      />
    </>
  );
}
