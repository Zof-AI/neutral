export {};

declare global {
  var zofNeutralUrl: {
    normalizeUrl: (raw: string) => string;
    isPlainHttpRemote: (raw: string) => boolean;
  };
}
