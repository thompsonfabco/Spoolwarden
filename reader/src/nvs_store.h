// NVS Preferences persistence for compiled/USB settings, remote config, and
// remembered printer/slot selection, plus the USB serial provisioning handler.
#pragma once

#include <string>

#include "reader_state.h"
#include "settings.h"

void loadSettings(ReaderState& st);
bool saveSettings(const reader::Settings& s);
void persistCompiledSettings(ReaderState& st);

void loadRemoteConfig(ReaderState& st);
void saveRemoteConfig(const reader::RemoteConfig& c);

void initSavedSelection(ReaderState& st);
void savePrinterChoice(ReaderState& st, const std::string& id);
void saveSlotChoice(ReaderState& st, const std::string& label);

// Poll USB serial for FK? / FK-SET provisioning commands.
void serialPoll(ReaderState& st);
