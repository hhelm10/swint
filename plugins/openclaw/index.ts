import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry";
import * as routing from "openclaw/plugin-sdk/routing";
import { connect } from "./connect.ts";

export default definePluginEntry({
  id: "swint",
  name: "swint",
  description: "Writes what the assistant does to a local folder, for swint watch. Never text, names or ids.",
  register(api: any) {
    connect(api, (routing as Record<string, unknown>).isIncognitoSessionKey);
  }, // if a later version has no such check, nothing is recorded
});
