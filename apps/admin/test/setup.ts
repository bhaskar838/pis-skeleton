import "@testing-library/jest-dom/vitest";

import { configure } from "@testing-library/react";

// What a test waits for comes at once; on a computer busy with every other test file, "at once" can be over a second.
configure({ asyncUtilTimeout: 5000 });
