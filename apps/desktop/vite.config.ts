import { defineConfig } from "vite";

export default defineConfig({
  clearScreen: false,
  build: { target: ["chrome105", "safari13"] },
});
