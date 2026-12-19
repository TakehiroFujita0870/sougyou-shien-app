import { createCloud } from './localNebulaField.js';

self.onmessage = ({ data }) => {
  const pixels = createCloud(data);
  self.postMessage(pixels, [pixels.buffer]);
};
