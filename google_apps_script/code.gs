/**
 * Google Apps Script Webhook for RentSearch Automated Rental Tracking System
 * Version 2.0 (Poland: Warsaw & Italy: Venezia/Mestre)
 *
 * HOW TO DEPLOY:
 * 1. Open your Google Sheet (e.g. https://sheets.new).
 * 2. Click: Extensions -> Apps Script.
 * 3. Delete any default code in the editor and paste this entire script.
 * 4. Click: Deploy -> New deployment.
 * 5. Select type: "Web app" (click gear icon next to "Select type" if needed).
 * 6. Set deployment configuration:
 *    - Description: "RentSearch Webhook Sync v2"
 *    - Execute as: "Me" (your Google account)
 *    - Who has access: "Anyone" (allows python pipeline to POST without OAuth tokens)
 * 7. Click "Deploy", then "Authorize access", choose your Google account.
 *    (If warned "Google hasn't verified this app", click "Advanced" -> "Go to (unsafe)" -> "Allow").
 * 8. Copy the Web App URL (format: https://script.google.com/macros/s/.../exec).
 * 9. Paste this URL into your .env file as:
 *    GOOGLE_SHEETS_WEBHOOK_URL="https://script.google.com/macros/s/.../exec"
 * 10. Run the Python pipeline with --sync-sheets to synchronize listings.
 */

function doPost(e) {
  try {
    if (!e || !e.postData || !e.postData.contents) {
      return jsonResponse({ status: "error", message: "Missing request body or postData" });
    }

    const payload = JSON.parse(e.postData.contents);

    // 0. Incoming Telegram Bot Webhook Update
    if (payload.update_id !== undefined && (payload.message || payload.callback_query)) {
      handleTelegramWebhookUpdate(payload);
      // CRITICAL: HtmlService prevents 302 redirect issues on Telegram webhooks
      return HtmlService.createHtmlOutput("OK");
    }

    const action = String(payload.action || "").toLowerCase();

    // Verify Telegram WebApp initData HMAC-SHA256 whenever provided
    const cfg = getBotConfig();
    if (payload.initData && String(payload.initData).trim().length > 0 && cfg.token) {
      const auth = verifyTelegramInitData(String(payload.initData), cfg.token);
      if (!auth.ok) {
        return jsonResponse({ status: "error", error: "Invalid Telegram initData" });
      }
      if (auth.userId) {
        payload.chat_id = auth.userId;
        if (payload.admin_chat_id !== undefined) {
          payload.admin_chat_id = auth.userId;
        }
      }
    }

    // 0b. Mini App API Actions via POST
    if (action === "save_preferences" || action === "save_settings") {
      return handleSavePreferences(payload);
    }
    if (action === "get_all_preferences") {
      return getAllPreferencesResponse();
    }
    if (action === "set_decision") {
      return handleSetDecision(payload);
    }
    if (action === "admin_set_status") {
      return handleAdminSetStatus(payload);
    }
    if (action === "trigger_scan") {
      return handleTriggerScanAction(payload);
    }
    if (action === "cleanup_sample_rows" || action === "cleanup_prod_data") {
      return handleCleanupSampleRows(payload);
    }
    if (action === "wipe_all_listings") {
      return handleWipeAllListings(payload);
    }

    // 1. Pull action via POST
    if (action === "get_users" || action === "pull_users") {
      return getUsersResponse();
    }

    // 2. Users & Access Management Sync
    if (payload.sheet_tab === "Users & Access" || action === "sync_users" || action === "register_user" || action === "update_request_count") {
      return handleUsersSync(payload);
    }

    return withScriptLock(function () {
      const ss = SpreadsheetApp.getActiveSpreadsheet();

      // Support single item or batch array of items
      const rawItems = payload.items || [payload];
      if (!Array.isArray(rawItems) || rawItems.length === 0) {
        return jsonResponse({ status: "success", rows_added: 0, message: "No items to synchronize" });
      }

      // Group items by target sheet tab
      const defaultTab = payload.sheet_tab || null;
      const tabGroups = {};

      rawItems.forEach(item => {
        const tabName = resolveTargetTab(item, defaultTab);
        if (!tabGroups[tabName]) {
          tabGroups[tabName] = [];
        }
        tabGroups[tabName].push(item);
      });

      let totalRowsProcessed = 0;
      const updatedTabs = [];

      // Process each tab group
      for (const tabName in tabGroups) {
        const items = tabGroups[tabName];
        const currency = resolveCurrency(tabName, payload.currency);

        let sheet = ss.getSheetByName(tabName);
        if (!sheet) {
          sheet = ss.insertSheet(tabName);
          setupHeaders(sheet, tabName, currency);
        } else if (sheet.getLastRow() === 0) {
          setupHeaders(sheet, tabName, currency);
        }

        items.forEach(item => {
          const rowData = buildRowData(item, currency);
          const existingRowIdx = findRowById(sheet, item.id);

          let targetRowIdx;
          if (existingRowIdx > 0) {
            // Idempotent upsert: overwrite existing row
            sheet.getRange(existingRowIdx, 1, 1, rowData.length).setValues([rowData]);
            targetRowIdx = existingRowIdx;
          } else {
            // Append new listing row
            sheet.appendRow(rowData);
            targetRowIdx = sheet.getLastRow();
          }

          // Apply visual styling, badges, and number formats
          styleRow(sheet, targetRowIdx, currency, item);
          upsertListingMetadata(ss, item);
          totalRowsProcessed++;
        });

        // Auto-resize columns and apply explicit column widths
        finalizeSheetLayout(sheet);
        updatedTabs.push(tabName);
      }

      return jsonResponse({
        status: "success",
        rows_added: totalRowsProcessed,
        tabs_updated: updatedTabs
      });
    });

  } catch (error) {
    return jsonResponse({
      status: "error",
      message: error.toString()
    });
  }
}

function doGet(e) {
  try {
    const action = (e && e.parameter && e.parameter.action) ? String(e.parameter.action).toLowerCase() : "";
    if (action === "get_users" || action === "pull_users" || (e && e.parameter && e.parameter.tab === "Users & Access")) {
      return getUsersResponse();
    }
    if (action === "get_listings") {
      return getListingsResponse(e.parameter || {});
    }
    if (action === "get_preferences") {
      return getPreferencesResponse(e.parameter && e.parameter.chat_id);
    }
    if (action === "get_all_preferences") {
      return getAllPreferencesResponse();
    }
    if (action === "get_wishlist") {
      return getWishlistResponse(e.parameter && e.parameter.chat_id);
    }
    return jsonResponse({
      status: "active",
      service: "RentSearch Google Sheets & Telegram Webhook v3",
      timestamp: new Date().toISOString()
    });
  } catch (error) {
    return jsonResponse({ status: "error", message: error.toString() });
  }
}

function jsonResponse(data) {
  return ContentService.createTextOutput(JSON.stringify(data))
    .setMimeType(ContentService.MimeType.JSON);
}

/**
 * Resolves the destination sheet tab:
 * "Poland (Warszawa)" for Poland / Warsaw
 * "Italy (Venezia)" for Italy / Venezia / Mestre
 */
function resolveTargetTab(item, defaultTab) {
  if (defaultTab && defaultTab !== "All Listings") {
    return defaultTab;
  }
  const country = String(item.country || "").trim().toLowerCase();
  const city = String(item.city || "").trim().toLowerCase();

  if (country.includes("poland") || country.includes("polska") || country === "pl" ||
      city.includes("warsaw") || city.includes("warszawa")) {
    return "Poland (Warszawa)";
  }
  if (country.includes("italy") || country.includes("italia") || country === "it" ||
      city.includes("venezia") || city.includes("mestre") || city.includes("venice") ||
      city.includes("treviso") || city.includes("tessera") || city.includes("favaro") ||
      city.includes("mogliano") || city.includes("quinto") || city.includes("preganziol") ||
      city.includes("marcon") || city.includes("spinea") || city.includes("casier")) {
    return "Italy (Venezia)";
  }
  return defaultTab || "Poland (Warszawa)";
}

/**
 * Resolves default currency based on tab name or item data.
 */
function resolveCurrency(tabName, explicitCurrency) {
  if (explicitCurrency) return explicitCurrency;
  if (tabName.includes("Italy") || tabName.includes("Venezia")) {
    return "EUR";
  }
  return "PLN";
}

/**
 * Escapes formulas and builds safe =HYPERLINK formula.
 */
function buildHyperlinkFormula(url, title) {
  const safeUrl = String(url || "").replace(/""/g, '"').replace(/"/g, '""').trim();
  let safeTitle = String(title || "Listing").replace(/""/g, '"').replace(/"/g, '""').replace(/[\r\n\t]+/g, " ").trim();
  if (!safeTitle) safeTitle = "Listing";

  if (safeUrl && (safeUrl.startsWith("http://") || safeUrl.startsWith("https://"))) {
    let sep = ",";
    try {
      const ss = SpreadsheetApp.getActiveSpreadsheet();
      const locale = ss ? String(ss.getSpreadsheetLocale() || "") : "";
      if (locale && !/^(en|ja|ko|zh)/i.test(locale)) {
        sep = ";";
      }
    } catch (_) {}
    return `=HYPERLINK("${safeUrl}"${sep} "${safeTitle}")`;
  }
  return sanitizeText(safeTitle);
}

/**
 * Mitigates formula injection (CWE-1236) by prefixing dangerous characters with single quote.
 */
function sanitizeText(val) {
  if (val === null || val === undefined) return "";
  let s = String(val).trim();
  if (/^[=+\-@]/.test(s)) {
    s = "'" + s;
  }
  return s;
}

/**
 * Checks for existing row by listing ID (Column 1) to support upsert.
 */
function findRowById(sheet, id) {
  if (!id) return -1;
  const lastRow = sheet.getLastRow();
  if (lastRow <= 1) return -1;

  const idValues = sheet.getRange(2, 1, lastRow - 1, 1).getValues();
  const targetId = String(id).replace(/^'+/, "").trim();

  for (let i = 0; i < idValues.length; i++) {
    if (String(idValues[i][0]).replace(/^'+/, "").trim() === targetId) {
      return i + 2; // 1-based row index in sheet
    }
  }
  return -1;
}

/**
 * Constructs the 24-column row data array.
 */
function buildRowData(item, currency) {
  const id = sanitizeText(item.id || "");
  const titleFormula = buildHyperlinkFormula(item.url, item.title);
  const city = sanitizeText(item.city || "");

  // Financial metrics
  const totalCost = Number(item.true_monthly_cost !== undefined ? item.true_monthly_cost : (item.total_real_price || item.effective_price || 0));
  const baseRent = Number(item.effective_price !== undefined ? item.effective_price : (item.base_rent || item.price_pln || item.price_eur || 0));
  const adminFee = Number(item.admin_fee || 0);
  const utilities = Number(item.estimated_utilities || 0);
  const itemCurrency = sanitizeText(item.currency || currency);

  // Property specs
  const areaSqm = Number(item.area_sqm || 0);
  const rooms = Number(item.rooms || 0);

  // Geospatial metrics
  const centerCommuteMin = Number(item.center_duration_min !== undefined ? item.center_duration_min : (item.commute_car_minutes || 0));
  const centerDistKm = Number(item.center_dist_km || 0);
  const secCenterCommuteMin = item.sec_center_duration_min !== null && item.sec_center_duration_min !== undefined ? Number(item.sec_center_duration_min) : "";
  const supermarketName = sanitizeText(item.supermarket_name || item.nearest_supermarket || "N/A");
  const supermarketWalkMin = Number(item.supermarket_walk_min !== undefined ? item.supermarket_walk_min : (item.supermarket_distance_meters ? Math.round(item.supermarket_distance_meters / 80) : 0));
  const transitDistM = Number(item.transit_dist_m || 0);
  const parksCount = item.parks_count !== undefined && item.parks_count !== null ? Number(item.parks_count) : "";

  // Hazards & Qualitative
  const hazards = sanitizeText(item.hazard_flags || item.environmental_hazards || "None");
  const renovation = sanitizeText(item.renovation_grade || item.renovation_quality || "Unknown");
  const petPolicy = sanitizeText(item.pet_policy || item.pets_allowed || "Unknown");
  const leaseTerms = sanitizeText(item.lease_terms || item.red_flags || "");

  // AI intelligence
  const suitabilityScore = Number(item.suitability_score !== undefined ? item.suitability_score : (item.ai_fit_score || 0));
  const aiSummary = sanitizeText(item.ai_summary || "");

  // Timestamp
  const syncedAt = sanitizeText(item.processed_at || item.created_at || new Date().toLocaleString());

  return [
    id,                     // Col 1
    titleFormula,           // Col 2
    city,                   // Col 3
    totalCost,              // Col 4
    baseRent,               // Col 5
    adminFee,               // Col 6
    utilities,              // Col 7
    itemCurrency,           // Col 8
    areaSqm,                // Col 9
    rooms,                  // Col 10
    centerCommuteMin,       // Col 11
    centerDistKm,           // Col 12
    secCenterCommuteMin,    // Col 13
    supermarketName,        // Col 14
    supermarketWalkMin,     // Col 15
    transitDistM,           // Col 16
    parksCount,             // Col 17
    hazards,                // Col 18
    renovation,             // Col 19
    petPolicy,              // Col 20
    leaseTerms,             // Col 21
    suitabilityScore,       // Col 22
    aiSummary,              // Col 23
    syncedAt                // Col 24
  ];
}

/**
 * Sets up frozen headers, colors, fonts, and borders.
 */
function setupHeaders(sheet, tabName, currency) {
  const adminLabel = currency === "EUR" ? "Admin / Spese Cond." : "Admin Fee / Czynsz";
  const headers = [
    "ID",
    "Title (Click to Open)",
    "City",
    `Total Real Cost (${currency})`,
    `Base Rent (${currency})`,
    `${adminLabel} (${currency})`,
    `Media Est. (${currency})`,
    "Currency",
    "Area (m²)",
    "Rooms",
    "Center Commute (min)",
    "Center Dist (km)",
    "Sec Center Commute (min)",
    "Nearest Supermarket",
    "Supermarket Walk (min)",
    "Transit Dist (m)",
    "Parks (1km)",
    "Hazards & Red Flags",
    "Renovation Grade",
    "Pets Policy",
    "Lease Terms",
    "AI Score (0-100)",
    "AI Executive Summary",
    "Synced At"
  ];

  sheet.appendRow(headers);

  const headerRange = sheet.getRange(1, 1, 1, headers.length);
  headerRange.setBackground("#1E293B"); // Slate-800
  headerRange.setFontColor("#FFFFFF");
  headerRange.setFontWeight("bold");
  headerRange.setFontSize(10);
  headerRange.setHorizontalAlignment("center");
  headerRange.setVerticalAlignment("middle");

  sheet.setFrozenRows(1);
  sheet.setRowHeight(1, 34);
}

/**
 * Formats row cells with badges, number formats, and wrapping.
 */
function styleRow(sheet, rowIdx, currency, item) {
  const suitabilityScore = Number(item.suitability_score !== undefined ? item.suitability_score : (item.ai_fit_score || 0));
  const renovation = String(item.renovation_grade || item.renovation_quality || "Unknown");
  const hazards = String(item.hazard_flags || item.environmental_hazards || "None");

  // Col 4-7: Price number formatting
  const priceFormat = currency === "EUR" ? "€#,##0" : '#,##0 "zł"';
  sheet.getRange(rowIdx, 4, 1, 4).setNumberFormat(priceFormat);

  // Col 9-12, 15-17: Numeric formatting
  sheet.getRange(rowIdx, 9).setNumberFormat("#,##0.0");  // Area
  sheet.getRange(rowIdx, 10).setNumberFormat("0");       // Rooms
  sheet.getRange(rowIdx, 11).setNumberFormat("0.0");     // Commute min
  sheet.getRange(rowIdx, 12).setNumberFormat("0.0");     // Dist km
  sheet.getRange(rowIdx, 15).setNumberFormat("0.0");     // Walk min
  sheet.getRange(rowIdx, 16).setNumberFormat("#,##0");   // Transit m

  // Col 18: Hazards & Red Flags Badge
  const hazardCell = sheet.getRange(rowIdx, 18);
  const hText = hazards.trim();
  const hasHazards = hText &&
    hText !== "None" &&
    hText !== "Clean Area" &&
    hText !== "Not Evaluated" &&
    !hText.toLowerCase().startsWith("none");

  if (hasHazards) {
    hazardCell.setBackground("#FEE2E2"); // Red light
    hazardCell.setFontColor("#991B1B");  // Red dark
    hazardCell.setFontWeight("bold");
  } else {
    hazardCell.setBackground("#F0FDF4"); // Soft green
    hazardCell.setFontColor("#15803D");  // Green
    hazardCell.setFontWeight("normal");
  }
  hazardCell.setWrap(true);

  // Col 19: Renovation Grade Badge
  const renoCell = sheet.getRange(rowIdx, 19);
  renoCell.setHorizontalAlignment("center");
  renoCell.setFontWeight("bold");
  const renoNorm = renovation.toLowerCase().trim();

  if (renoNorm.includes("luxury")) {
    renoCell.setBackground("#F3E8FF"); // Purple-100
    renoCell.setFontColor("#6B21A8");  // Purple-800
  } else if (renoNorm.includes("modern")) {
    renoCell.setBackground("#DBEAFE"); // Blue-100
    renoCell.setFontColor("#1E40AF");  // Blue-800
  } else if (renoNorm.includes("good")) {
    renoCell.setBackground("#DCFCE7"); // Green-100
    renoCell.setFontColor("#166534");  // Green-800
  } else if (renoNorm.includes("dated")) {
    renoCell.setBackground("#FFEDD5"); // Amber-100
    renoCell.setFontColor("#9A3412");  // Amber-800
  } else if (renoNorm.includes("needs renovation") || renoNorm.includes("poor")) {
    renoCell.setBackground("#FEE2E2"); // Red-100
    renoCell.setFontColor("#991B1B");  // Red-800
  } else {
    renoCell.setBackground("#F1F5F9"); // Slate-100
    renoCell.setFontColor("#475569");  // Slate-600
  }

  // Col 22: AI Suitability Score Badge
  const scoreCell = sheet.getRange(rowIdx, 22);
  scoreCell.setHorizontalAlignment("center");
  scoreCell.setFontWeight("bold");
  if (suitabilityScore >= 80) {
    scoreCell.setBackground("#DCFCE7"); // Emerald-100
    scoreCell.setFontColor("#166534");  // Emerald-800
  } else if (suitabilityScore >= 60) {
    scoreCell.setBackground("#FEF9C3"); // Yellow-100
    scoreCell.setFontColor("#854D0E");  // Amber-800
  } else {
    scoreCell.setBackground("#FEE2E2"); // Red-100
    scoreCell.setFontColor("#991B1B");  // Red-800
  }

  // Col 21 & Col 23: Text wrapping
  sheet.getRange(rowIdx, 21).setWrap(true); // Lease Terms
  sheet.getRange(rowIdx, 23).setWrap(true); // AI Executive Summary
}

/**
 * Adjusts column widths for readability.
 */
function finalizeSheetLayout(sheet) {
  sheet.autoResizeColumns(1, 24);

  // Set explicit minimum readable widths for content-heavy columns
  sheet.setColumnWidth(1, 130);  // ID
  sheet.setColumnWidth(2, 280);  // Title (hyperlink)
  sheet.setColumnWidth(14, 160); // Nearest Supermarket
  sheet.setColumnWidth(18, 220); // Hazards & Red Flags
  sheet.setColumnWidth(21, 220); // Lease Terms
  sheet.setColumnWidth(23, 340); // AI Executive Summary
}

/**
 * Handles user synchronization for 'Users & Access' tab.
 */
function handleUsersSync(payload) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = ss.getSheetByName("Users & Access");
  if (!sheet) {
    sheet = ss.insertSheet("Users & Access");
    setupUsersHeaders(sheet);
  } else if (sheet.getLastRow() === 0) {
    setupUsersHeaders(sheet);
  }

  const items = Array.isArray(payload.items) ? payload.items : [payload];
  const action = String(payload.action || "").toLowerCase();
  let rowsProcessed = 0;

  items.forEach(item => {
    const rawId = item.chat_id || item.user_id;
    if (!rawId) return;
    const userId = String(rawId).trim();
    const rawUsername = String(item.username || "").trim();
    const username = rawUsername ? (rawUsername.startsWith("@") ? rawUsername : "@" + rawUsername) : "";
    const regTimestamp = String(item.registration_timestamp || item.registered_at || new Date().toISOString());
    const requestCount = Number(item.request_count || 0);
    const incomingStatus = String(item.status || "pending").trim().toLowerCase();

    const existingRowIdx = findRowById(sheet, userId);

    if (existingRowIdx > 0) {
      if (action === "update_request_count") {
        sheet.getRange(existingRowIdx, 4).setValue(requestCount);
      } else {
        // Admin status preservation invariant:
        // Do not overwrite an existing 'active' or 'banned' status with default 'pending'
        const currentStatus = String(sheet.getRange(existingRowIdx, 5).getValue()).trim().toLowerCase();
        const effectiveStatus = (currentStatus === "active" || currentStatus === "banned") && incomingStatus === "pending"
          ? currentStatus
          : incomingStatus;

        const existingUsername = sheet.getRange(existingRowIdx, 2).getValue();
        const existingRegTimestamp = sheet.getRange(existingRowIdx, 3).getValue();
        const rowData = [
          userId,
          username || existingUsername,
          regTimestamp || existingRegTimestamp,
          requestCount,
          effectiveStatus
        ];
        sheet.getRange(existingRowIdx, 1, 1, 5).setValues([rowData]);
        styleUserRow(sheet, existingRowIdx, effectiveStatus);
      }
    } else {
      const rowData = [userId, username, regTimestamp, requestCount, incomingStatus];
      sheet.appendRow(rowData);
      const newRowIdx = sheet.getLastRow();
      sheet.getRange(newRowIdx, 1).setNumberFormat("@");
      styleUserRow(sheet, newRowIdx, incomingStatus);
    }
    rowsProcessed++;
  });

  return jsonResponse({
    status: "success",
    rows_added: rowsProcessed,
    sheet_tab: "Users & Access"
  });
}

/**
 * Returns JSON containing all user access records.
 */
function getUsersResponse() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = ss.getSheetByName("Users & Access");
  if (!sheet || sheet.getLastRow() <= 1) {
    return jsonResponse({
      status: "success",
      users: {},
      user_list: [],
      count: 0
    });
  }

  const lastRow = sheet.getLastRow();
  const numRows = lastRow - 1;
  const numCols = Math.max(sheet.getLastColumn(), 5);
  const data = sheet.getRange(2, 1, numRows, numCols).getValues();

  const usersMap = {};
  const userList = [];

  for (let i = 0; i < data.length; i++) {
    const row = data[i];
    const rawId = row[0];
    if (rawId === null || rawId === undefined || String(rawId).trim() === "") continue;

    const userId = String(rawId).trim();
    const username = String(row[1] || "").trim();
    const registeredAt = String(row[2] || "").trim();
    const requestCount = Number(row[3]) || 0;
    const rawStatus = String(row[4] || "pending").trim().toLowerCase();
    const status = (rawStatus === "active" || rawStatus === "banned") ? rawStatus : "pending";

    usersMap[userId] = status;
    userList.push({
      chat_id: userId,
      user_id: userId,
      username: username,
      registration_timestamp: registeredAt,
      registered_at: registeredAt,
      request_count: requestCount,
      status: status
    });
  }

  return jsonResponse({
    status: "success",
    users: usersMap,
    user_list: userList,
    count: userList.length
  });
}

function setupUsersHeaders(sheet) {
  const headers = [
    "User ID",
    "Username",
    "Registration Timestamp",
    "Request Count",
    "Status"
  ];
  sheet.appendRow(headers);
  const headerRange = sheet.getRange(1, 1, 1, headers.length);
  headerRange.setBackground("#1E293B"); // Slate-800
  headerRange.setFontColor("#FFFFFF");
  headerRange.setFontWeight("bold");
  headerRange.setFontSize(10);
  headerRange.setHorizontalAlignment("center");
  headerRange.setVerticalAlignment("middle");
  sheet.setFrozenRows(1);
  sheet.setRowHeight(1, 34);

  sheet.getRange("A:A").setNumberFormat("@");
  sheet.getRange("D:D").setNumberFormat("#,##0");

  sheet.setColumnWidth(1, 140);
  sheet.setColumnWidth(2, 160);
  sheet.setColumnWidth(3, 200);
  sheet.setColumnWidth(4, 120);
  sheet.setColumnWidth(5, 120);
}

function styleUserRow(sheet, rowIdx, status) {
  sheet.getRange(rowIdx, 1).setHorizontalAlignment("center");
  sheet.getRange(rowIdx, 2).setHorizontalAlignment("left");
  sheet.getRange(rowIdx, 3).setHorizontalAlignment("center");
  sheet.getRange(rowIdx, 4).setHorizontalAlignment("right");
  sheet.getRange(rowIdx, 4).setNumberFormat("#,##0");

  const statusCell = sheet.getRange(rowIdx, 5);
  statusCell.setHorizontalAlignment("center");
  statusCell.setFontWeight("bold");

  const norm = String(status || "pending").trim().toLowerCase();
  if (norm === "active") {
    statusCell.setBackground("#DCFCE7");
    statusCell.setFontColor("#166534");
  } else if (norm === "banned") {
    statusCell.setBackground("#FEE2E2");
    statusCell.setFontColor("#991B1B");
  } else {
    statusCell.setBackground("#FEF9C3");
    statusCell.setFontColor("#854D0E");
  }
}

// ============================================================================
// 24/7 TELEGRAM BOT WEBHOOK & MINI APP REST API BRIDGE (Variant 2 Hybrid)
// ============================================================================

function getBotConfig() {
  const props = PropertiesService.getScriptProperties();
  return {
    token: props.getProperty("TELEGRAM_BOT_TOKEN") || "",
    adminId: String(props.getProperty("ADMIN_CHAT_ID") || "741845719").trim(),
    webappUrl: String(props.getProperty("WEBAPP_URL") || "").replace(/\/+$/, ""),
    githubRepo: String(props.getProperty("GITHUB_REPO") || "").trim(),
    githubToken: String(props.getProperty("GITHUB_TOKEN") || "").trim()
  };
}

/**
 * Run ONCE in Apps Script Editor after filling in your values, or set via Project Settings -> Script Properties.
 */
function setupRentSearchProperties() {
  const props = PropertiesService.getScriptProperties();
  props.setProperties({
    ADMIN_CHAT_ID: "741845719",
    // TELEGRAM_BOT_TOKEN: "PASTE_BOT_TOKEN_HERE",
    // WEBAPP_URL: "https://<user>.github.io/<repo>/app.html?api=" + ScriptApp.getService().getUrl(),
    // GITHUB_REPO: "<user>/RentSearch",
    // GITHUB_TOKEN: "ghp_..."
  }, false);
  Logger.log("Script properties initialized. Check Project Settings -> Script Properties.");
}

function setTelegramWebhook() {
  const cfg = getBotConfig();
  if (!cfg.token) throw new Error("Set TELEGRAM_BOT_TOKEN in Script Properties first!");
  const webAppUrl = ScriptApp.getService().getUrl();
  const apiUrl = "https://api.telegram.org/bot" + cfg.token + "/setWebhook?url=" + encodeURIComponent(webAppUrl);
  const resp = UrlFetchApp.fetch(apiUrl, { muteHttpExceptions: true });
  Logger.log(resp.getContentText());
  return resp.getContentText();
}

function deleteTelegramWebhook() {
  const cfg = getBotConfig();
  if (!cfg.token) throw new Error("Set TELEGRAM_BOT_TOKEN in Script Properties first!");
  const resp = UrlFetchApp.fetch("https://api.telegram.org/bot" + cfg.token + "/deleteWebhook", { muteHttpExceptions: true });
  Logger.log(resp.getContentText());
  return resp.getContentText();
}

function getTelegramWebhookInfo() {
  const cfg = getBotConfig();
  if (!cfg.token) throw new Error("Set TELEGRAM_BOT_TOKEN in Script Properties first!");
  const resp = UrlFetchApp.fetch("https://api.telegram.org/bot" + cfg.token + "/getWebhookInfo", { muteHttpExceptions: true });
  Logger.log(resp.getContentText());
  return resp.getContentText();
}

function buildWebAppUrl(rawUrl, hashFragment) {
  const clean = String(rawUrl || "").trim().replace(/\/+$/, "");
  if (!clean) return "";
  const parts = clean.split("?");
  const basePath = parts[0];
  const query = parts.length > 1 ? ("?" + parts.slice(1).join("?")) : "";
  const withHtml = basePath.endsWith(".html") ? basePath : (basePath + "/app.html");
  return withHtml + query + (hashFragment ? ("#" + hashFragment) : "");
}

function setTelegramMenuButton() {
  const cfg = getBotConfig();
  if (!cfg.token || !cfg.webappUrl) throw new Error("Set TELEGRAM_BOT_TOKEN and WEBAPP_URL in Script Properties first!");
  const appUrl = buildWebAppUrl(cfg.webappUrl, "");
  const resp = tgApiCall(cfg.token, "setChatMenuButton", {
    menu_button: { type: "web_app", text: "📱 RentSearch", web_app: { url: appUrl } }
  });
  Logger.log(JSON.stringify(resp));
  return resp;
}

function tgApiCall(token, method, payload) {
  if (!token) return { ok: false, error: "Missing TELEGRAM_BOT_TOKEN" };
  try {
    const resp = UrlFetchApp.fetch("https://api.telegram.org/bot" + token + "/" + method, {
      method: "post",
      contentType: "application/json",
      payload: JSON.stringify(payload),
      muteHttpExceptions: true
    });
    return JSON.parse(resp.getContentText());
  } catch (err) {
    Logger.log("tgApiCall error (" + method + "): " + err.toString());
    return { ok: false, error: err.toString() };
  }
}

function checkOrRegisterUserInSheet(chatId, username, cfg) {
  const cid = String(chatId || "").trim();
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = ss.getSheetByName("Users & Access");
  if (!sheet) {
    sheet = ss.insertSheet("Users & Access");
    setupUsersHeaders(sheet);
  } else if (sheet.getLastRow() === 0) {
    setupUsersHeaders(sheet);
  }

  const isAdmin = cid === cfg.adminId;
  const rowIdx = findRowById(sheet, cid);
  const nowIso = new Date().toISOString();

  if (rowIdx > 0) {
    let curStatus = String(sheet.getRange(rowIdx, 5).getValue() || "pending").trim().toLowerCase();
    if (isAdmin && curStatus !== "active") {
      curStatus = "active";
      sheet.getRange(rowIdx, 5).setValue("active");
      styleUserRow(sheet, rowIdx, "active");
    }
    if (curStatus === "active") {
      const cnt = Number(sheet.getRange(rowIdx, 4).getValue() || 0) + 1;
      sheet.getRange(rowIdx, 4).setValue(cnt);
    }
    return { status: curStatus, isNew: false, isAdmin: isAdmin };
  }

  const initStatus = isAdmin ? "active" : "pending";
  const uname = username ? (String(username).startsWith("@") ? username : "@" + username) : "";
  sheet.appendRow([cid, uname, nowIso, isAdmin ? 1 : 0, initStatus]);
  const newRowIdx = sheet.getLastRow();
  sheet.getRange(newRowIdx, 1).setNumberFormat("@");
  styleUserRow(sheet, newRowIdx, initStatus);
  return { status: initStatus, isNew: true, isAdmin: isAdmin };
}

function setUserStatusInSheet(targetId, newStatus) {
  const cid = String(targetId || "").trim();
  const norm = String(newStatus || "pending").trim().toLowerCase();
  if (!["pending", "active", "banned"].includes(norm)) return false;

  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = ss.getSheetByName("Users & Access");
  if (!sheet) {
    sheet = ss.insertSheet("Users & Access");
    setupUsersHeaders(sheet);
  }
  const rowIdx = findRowById(sheet, cid);
  if (rowIdx > 0) {
    sheet.getRange(rowIdx, 5).setValue(norm);
    styleUserRow(sheet, rowIdx, norm);
  } else {
    sheet.appendRow([cid, "", new Date().toISOString(), 0, norm]);
    const newRowIdx = sheet.getLastRow();
    sheet.getRange(newRowIdx, 1).setNumberFormat("@");
    styleUserRow(sheet, newRowIdx, norm);
  }
  return true;
}

function triggerGitHubWorkflow(city, cfg, extraInputs) {
  if (!cfg.githubRepo || !cfg.githubToken) {
    return {
      ok: false,
      reason: "Для автозапуска добавьте GITHUB_TOKEN в Apps Script → Project Settings → Script Properties."
    };
  }
  try {
    const opts = extraInputs || {};
    const url = "https://api.github.com/repos/" + cfg.githubRepo + "/actions/workflows/scheduled-scan.yml/dispatches";
    const dispatchInputs = {
      city: String(city || "all"),
      limit: String(opts.limit || "25")
    };
    if (opts.target_chat_id) dispatchInputs.target_chat_id = String(opts.target_chat_id);
    if (opts.trigger_source) dispatchInputs.trigger_source = String(opts.trigger_source);
    const resp = UrlFetchApp.fetch(url, {
      method: "post",
      contentType: "application/json",
      headers: {
        Authorization: "Bearer " + cfg.githubToken,
        Accept: "application/vnd.github+json",
        "User-Agent": "RentSearch-GAS"
      },
      payload: JSON.stringify({ ref: "main", inputs: dispatchInputs }),
      muteHttpExceptions: true
    });
    const code = resp.getResponseCode();
    return { ok: code >= 200 && code < 300, status: code };
  } catch (err) {
    return { ok: false, reason: err.toString() };
  }
}

function withScriptLock(fn) {
  let lock = null;
  try {
    lock = LockService.getScriptLock();
    lock.waitLock(15000);
  } catch (_) {
    lock = null;
  }
  try {
    return fn();
  } finally {
    if (lock) {
      try { lock.releaseLock(); } catch (_) {}
    }
  }
}

function escapeHtml(val) {
  return String(val === null || val === undefined ? "" : val)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function isSafeHttpUrl(url) {
  const s = String(url || "").trim();
  return /^https?:\/\//i.test(s);
}

function verifyTelegramInitData(initData, botToken) {
  try {
    const raw = String(initData || "").trim();
    if (!raw || !botToken) return { ok: false, error: "Empty initData" };
    const pairs = raw.split("&");
    let hashHex = "";
    const checkPairs = [];
    let userId = "";
    for (let i = 0; i < pairs.length; i++) {
      const eq = pairs[i].indexOf("=");
      if (eq === -1) continue;
      const k = decodeURIComponent(pairs[i].slice(0, eq));
      const v = decodeURIComponent(pairs[i].slice(eq + 1).replace(/\+/g, " "));
      if (k === "hash") {
        hashHex = v.toLowerCase();
      } else {
        checkPairs.push(k + "=" + v);
        if (k === "user") {
          try {
            const uObj = JSON.parse(v);
            if (uObj && uObj.id) userId = String(uObj.id);
          } catch (_) {}
        }
      }
    }
    if (!hashHex) return { ok: false, error: "Missing hash" };
    checkPairs.sort();
    const dataCheckString = checkPairs.join("\n");
    const secretKeyBytes = Utilities.computeHmacSha256Signature(
      Utilities.newBlob(botToken).getBytes(),
      Utilities.newBlob("WebAppData").getBytes()
    );
    const calcBytes = Utilities.computeHmacSha256Signature(
      Utilities.newBlob(dataCheckString).getBytes(),
      secretKeyBytes
    );
    const calcHex = calcBytes.map(function (b) {
      return (b < 0 ? b + 256 : b).toString(16).padStart(2, "0");
    }).join("");
    if (calcHex !== hashHex) {
      return { ok: false, error: "Signature mismatch" };
    }
    return { ok: true, userId: userId };
  } catch (err) {
    return { ok: false, error: err.toString() };
  }
}

function getSavedUserCity(chatId) {
  try {
    const prefsObj = JSON.parse(getPreferencesResponse(chatId).getContent());
    const c = prefsObj && prefsObj.preferences && prefsObj.preferences.city ? String(prefsObj.preferences.city).toLowerCase() : "all";
    return c || "all";
  } catch (_) {
    return "all";
  }
}

function handleTelegramWebhookUpdate(update) {
  const cfg = getBotConfig();
  if (!cfg.token) return;

  if (update.message) {
    const msg = update.message;
    const chatId = String(msg.chat.id);
    const username = msg.from && msg.from.username ? msg.from.username : "";
    const userState = checkOrRegisterUserInSheet(chatId, username, cfg);

    if (userState.status !== "active") {
      if (userState.status === "banned") {
        tgApiCall(cfg.token, "sendMessage", { chat_id: chatId, text: "⛔ <b>Доступ запрещён.</b>", parse_mode: "HTML" });
      } else {
        tgApiCall(cfg.token, "sendMessage", {
          chat_id: chatId,
          text: "⏳ <b>Ваш аккаунт ожидает подтверждения администратора (pending).</b>",
          parse_mode: "HTML"
        });
        if (userState.isNew && cfg.adminId && chatId !== cfg.adminId) {
          tgApiCall(cfg.token, "sendMessage", {
            chat_id: cfg.adminId,
            text: "🔔 <b>Новый запрос на доступ:</b> <code>" + escapeHtml(chatId) + "</code>" + (username ? " (@" + escapeHtml(username) + ")" : ""),
            parse_mode: "HTML",
            reply_markup: {
              inline_keyboard: [[
                { text: "✅ Одобрить", callback_data: "admin:approve:" + chatId },
                { text: "⛔ Бан", callback_data: "admin:ban:" + chatId }
              ]]
            }
          });
        }
      }
      return;
    }

    if (msg.web_app_data && msg.web_app_data.data) {
      try {
        const prefs = JSON.parse(msg.web_app_data.data);
        prefs.chat_id = chatId;
        const saved = savePreferencesRecord(prefs);
        const scanRes = triggerGitHubWorkflow(saved.city || "all", cfg, {
          target_chat_id: chatId,
          trigger_source: "filter_saved",
          limit: "25"
        });
        const scanNote = scanRes && scanRes.ok
          ? "\n🔍 Автопоиск сразу запущен — новые варианты придут через 2–3 минуты!"
          : "";
        tgApiCall(cfg.token, "sendMessage", { chat_id: chatId, text: "✅ <b>Настройки и полигон карты сохранены в Google Sheets!</b>" + scanNote, parse_mode: "HTML" });
      } catch (err) {
        tgApiCall(cfg.token, "sendMessage", { chat_id: chatId, text: "⚠️ Ошибка сохранения: " + err.toString() });
      }
      return;
    }

    const text = String(msg.text || "").trim();
    const parts = text.split(/\s+/);
    const cmd = (parts[0] || "").split("@")[0].toLowerCase();

    if (cmd === "/start" || cmd === "/settings") {
      const kb = [];
      if (cfg.webappUrl) {
        const appUrl = buildWebAppUrl(cfg.webappUrl, cmd === "/settings" ? "settings" : "");
        kb.push([{ text: cmd === "/settings" ? "⚙️ Открыть карту и настройки" : "🚀 Открыть Mini App 2.0", web_app: { url: appUrl } }]);
      }
      kb.push([
        { text: "🔍 Запустить скан сейчас", callback_data: "cmd:check_now" },
        { text: "❤️ Избранное", callback_data: "cmd:wishlist" }
      ]);
      tgApiCall(cfg.token, "sendMessage", {
        chat_id: chatId,
        text: "🏠 <b>RentSearch (24/7 Облачный режим)</b>\n\nОткройте Mini App 2.0 для просмотра фото, избранного, карты полигона и админки или запустите сканирование.",
        parse_mode: "HTML",
        reply_markup: { inline_keyboard: kb }
      });
    } else if (cmd === "/wishlist") {
      sendWishlistMessageToChat(chatId, cfg);
    } else if (cmd === "/check_now" || cmd === "/search") {
      const scanCity = getSavedUserCity(chatId);
      const scanRes = triggerGitHubWorkflow(scanCity, cfg);
      tgApiCall(cfg.token, "sendMessage", {
        chat_id: chatId,
        text: scanRes.ok ? "🔍 <b>Запущен фоновый Python+Vision поиск в GitHub Actions!</b>" : ("ℹ️ Ручной запуск: " + escapeHtml(scanRes.reason || "настройте GITHUB_TOKEN")),
        parse_mode: "HTML"
      });
    } else if (cmd === "/admin" && userState.isAdmin) {
      const usersPayload = JSON.parse(getUsersResponse().getContent());
      const rows = (usersPayload.user_list || []).slice(0, 15).map(u => "• <code>" + escapeHtml(u.chat_id) + "</code> " + escapeHtml(u.username) + " — <b>" + escapeHtml(u.status) + "</b>");
      tgApiCall(cfg.token, "sendMessage", {
        chat_id: chatId,
        text: "🛡️ <b>Админ-панель:</b>\n\n" + rows.join("\n") + "\n\nКоманды: <code>/approve ID</code> | <code>/ban ID</code>",
        parse_mode: "HTML"
      });
    } else if ((cmd === "/approve" || cmd === "/ban") && parts[1] && userState.isAdmin) {
      const targetUid = String(parts[1]).trim();
      const st = cmd === "/approve" ? "active" : "banned";
      setUserStatusInSheet(targetUid, st);
      tgApiCall(cfg.token, "sendMessage", { chat_id: chatId, text: "✅ Пользователь <code>" + escapeHtml(targetUid) + "</code> → <b>" + st + "</b>", parse_mode: "HTML" });
      if (st === "active") {
        tgApiCall(cfg.token, "sendMessage", { chat_id: targetUid, text: "🎉 <b>Ваш аккаунт активирован!</b> Нажмите /start.", parse_mode: "HTML" });
      }
    }
    return;
  }

  if (update.callback_query) {
    const cb = update.callback_query;
    const chatId = String((cb.message && cb.message.chat && cb.message.chat.id) || cb.from.id);
    const messageId = cb.message && cb.message.message_id ? cb.message.message_id : null;
    const data = String(cb.data || "");
    const userState = checkOrRegisterUserInSheet(chatId, cb.from.username || "", cfg);
    if (userState.status !== "active") {
      tgApiCall(cfg.token, "answerCallbackQuery", { callback_query_id: cb.id, text: "⛔ Доступ ограничен", show_alert: true });
      return;
    }

    if (data.startsWith("admin:") && userState.isAdmin) {
      tgApiCall(cfg.token, "answerCallbackQuery", { callback_query_id: cb.id });
      const segs = data.split(":");
      if (segs[1] === "approve" && segs[2]) {
        const uid = String(segs[2]).trim();
        setUserStatusInSheet(uid, "active");
        tgApiCall(cfg.token, "sendMessage", { chat_id: chatId, text: "✅ Одобрен: <code>" + escapeHtml(uid) + "</code>", parse_mode: "HTML" });
        tgApiCall(cfg.token, "sendMessage", { chat_id: uid, text: "🎉 <b>Ваш доступ открыт!</b> Нажмите /start.", parse_mode: "HTML" });
      } else if (segs[1] === "ban" && segs[2]) {
        const uid = String(segs[2]).trim();
        setUserStatusInSheet(uid, "banned");
        tgApiCall(cfg.token, "sendMessage", { chat_id: chatId, text: "⛔ Заблокирован: <code>" + escapeHtml(uid) + "</code>", parse_mode: "HTML" });
      } else if (segs[1] === "pending" || segs[1] === "refresh") {
        const usersPayload = JSON.parse(getUsersResponse().getContent());
        const ulist = (usersPayload.user_list || []).filter(u => segs[1] === "refresh" || u.status === "pending");
        const lines = ulist.slice(0, 15).map(u => "• <code>" + escapeHtml(u.chat_id) + "</code> " + escapeHtml(u.username) + " — <b>" + escapeHtml(u.status) + "</b>");
        tgApiCall(cfg.token, "sendMessage", {
          chat_id: chatId,
          text: lines.length ? ("🛡️ <b>Пользователи:</b>\n" + lines.join("\n")) : "ℹ️ Список пуст.",
          parse_mode: "HTML"
        });
      }
    } else if (data.startsWith("fav:") || data.startsWith("pass:")) {
      const colonIdx = data.indexOf(":");
      const verb = data.slice(0, colonIdx);
      const listingId = data.slice(colonIdx + 1).trim();
      if (listingId) {
        saveDecisionRecord(chatId, listingId, verb === "fav" ? "wishlist" : "archived");
      }
      const feedback = verb === "fav" ? "❤️ Добавлено в избранное!" : "👎 Скрыто в архив";
      tgApiCall(cfg.token, "answerCallbackQuery", { callback_query_id: cb.id, text: feedback });
      if (verb === "pass" && messageId) {
        tgApiCall(cfg.token, "editMessageReplyMarkup", {
          chat_id: chatId,
          message_id: messageId,
          reply_markup: { inline_keyboard: [] }
        });
      } else if (verb === "fav") {
        tgApiCall(cfg.token, "sendMessage", { chat_id: chatId, text: feedback });
      }
    } else if (data === "cmd:check_now") {
      tgApiCall(cfg.token, "answerCallbackQuery", { callback_query_id: cb.id });
      const scanCity = getSavedUserCity(chatId);
      const scanRes = triggerGitHubWorkflow(scanCity, cfg);
      tgApiCall(cfg.token, "sendMessage", {
        chat_id: chatId,
        text: scanRes.ok ? "🔍 <b>Скан запущен!</b>" : ("ℹ️ " + escapeHtml(scanRes.reason || "настройте GITHUB_TOKEN")),
        parse_mode: "HTML"
      });
    } else if (data === "cmd:wishlist") {
      tgApiCall(cfg.token, "answerCallbackQuery", { callback_query_id: cb.id });
      sendWishlistMessageToChat(chatId, cfg);
    } else if (data === "cmd:settings") {
      tgApiCall(cfg.token, "answerCallbackQuery", { callback_query_id: cb.id });
      const sKb = cfg.webappUrl
        ? { inline_keyboard: [[{ text: "⚙️ Открыть карту и настройки", web_app: { url: buildWebAppUrl(cfg.webappUrl, "settings") } }]] }
        : undefined;
      tgApiCall(cfg.token, "sendMessage", {
        chat_id: chatId,
        text: "⚙️ Откройте настройки и полигон карты по кнопке ниже:",
        reply_markup: sKb
      });
    } else if (data === "cmd:status") {
      tgApiCall(cfg.token, "answerCallbackQuery", { callback_query_id: cb.id });
      tgApiCall(cfg.token, "sendMessage", {
        chat_id: chatId,
        text: "✅ Бот работает в облачном режиме 24/7. Проверка объявлений каждые 2 часа."
      });
    } else {
      tgApiCall(cfg.token, "answerCallbackQuery", { callback_query_id: cb.id });
    }
  }
}

function sendWishlistMessageToChat(chatId, cfg) {
  const wishPayload = JSON.parse(getWishlistResponse(chatId).getContent());
  const items = wishPayload.listings || [];
  const kb = [];
  if (cfg.webappUrl) {
    kb.push([{ text: "❤️ Открыть избранное в Mini App", web_app: { url: buildWebAppUrl(cfg.webappUrl, "wishlist") } }]);
  }
  if (!items.length) {
    tgApiCall(cfg.token, "sendMessage", {
      chat_id: chatId,
      text: "❤️ <b>Список избранного пока пуст.</b>\nОтмечайте понравившиеся квартиры в карточках бота или в Mini App.",
      parse_mode: "HTML",
      reply_markup: kb.length ? { inline_keyboard: kb } : undefined
    });
    return;
  }
  const lines = items.slice(0, 10).map((it, idx) => {
    const price = it.effective_price || it.true_monthly_cost || 0;
    const curr = escapeHtml(it.currency || "PLN");
    const title = escapeHtml(it.title || "Объявление");
    const safeUrl = isSafeHttpUrl(it.url) ? escapeHtml(String(it.url).trim()) : "";
    return (idx + 1) + ". " + (safeUrl ? ('<a href="' + safeUrl + '">' + title + "</a>") : title) + " — <b>" + escapeHtml(price) + " " + curr + "</b>";
  });
  tgApiCall(cfg.token, "sendMessage", {
    chat_id: chatId,
    text: "❤️ <b>Избранное (" + items.length + "):</b>\n\n" + lines.join("\n"),
    parse_mode: "HTML",
    disable_web_page_preview: true,
    reply_markup: kb.length ? { inline_keyboard: kb } : undefined
  });
}

function upsertListingMetadata(ss, item) {
  const id = String(item.id || "").trim();
  if (!id) return;
  let metaSheet = ss.getSheetByName("Listings Metadata");
  if (!metaSheet) {
    metaSheet = ss.insertSheet("Listings Metadata");
    metaSheet.appendRow(["id", "json_meta", "updated_at"]);
  }
  const meta = {
    id: id,
    title: String(item.title || "").replace(/^'+/, "").replace(/""/g, '"').trim(),
    url: String(item.url || ""),
    photos: Array.isArray(item.photos) ? item.photos.slice(0, 8) : [],
    deal_type: String(item.deal_type || "rent"),
    property_type: String(item.property_type || "apartment"),
    transit_duration_min: Number(item.transit_duration_min || item.commute_transit_minutes || item.sec_center_duration_min || 0),
    source: String(item.source || "sheets"),
    scam_warnings: Array.isArray(item.scam_warnings) ? item.scam_warnings : [],
    price_per_sqm: item.price_per_sqm !== undefined ? item.price_per_sqm : null,
    previous_price: item.previous_price !== undefined ? item.previous_price : null,
    price_drop_percent: item.price_drop_percent !== undefined ? item.price_drop_percent : null,
    latitude: Number(item.latitude || 0),
    longitude: Number(item.longitude || 0)
  };
  const now = new Date().toISOString();
  const raw = JSON.stringify(meta);
  const idx = findRowById(metaSheet, id);
  if (idx > 0) {
    metaSheet.getRange(idx, 1, 1, 3).setValues([[id, raw, now]]);
  } else {
    metaSheet.appendRow([id, raw, now]);
  }
}

function getListingMetadataMap(ss) {
  const out = {};
  const metaSheet = ss.getSheetByName("Listings Metadata");
  if (!metaSheet || metaSheet.getLastRow() <= 1) return out;
  const rows = metaSheet.getRange(2, 1, metaSheet.getLastRow() - 1, 2).getValues();
  rows.forEach(r => {
    const id = String(r[0] || "").trim();
    if (!id) return;
    try {
      out[id] = JSON.parse(String(r[1] || "{}"));
    } catch (_) {}
  });
  return out;
}

function getUserDecisionsMap(ss, chatId) {
  const out = {};
  const decSheet = ss.getSheetByName("User Decisions");
  if (!decSheet || decSheet.getLastRow() <= 1) return out;
  const targetCid = String(chatId || "741845719").trim();
  const rows = decSheet.getRange(2, 1, decSheet.getLastRow() - 1, 4).getValues();
  rows.forEach(r => {
    if (String(r[0] || "").trim() === targetCid) {
      out[String(r[1] || "").trim()] = String(r[2] || "new").trim().toLowerCase();
    }
  });
  return out;
}

function extractUrlFromHyperlinkFormula(formula) {
  const s = String(formula || "");
  const m = s.match(/^=HYPERLINK\("([^"]+)"/i);
  return m ? m[1].replace(/""/g, '"') : "";
}

function extractTitleFromHyperlinkFormula(formula) {
  const s = String(formula || "");
  const m = s.match(/^=HYPERLINK\("[^"]+"\s*[,;]\s*"([\s\S]*)"\)\s*$/i);
  return m ? m[1].replace(/""/g, '"').trim() : "";
}

function collectListingsFromSheets(params, includeArchived) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const tabNames = ["Poland (Warszawa)", "Italy (Venezia)"];
  const metaMap = getListingMetadataMap(ss);
  const decisions = getUserDecisionsMap(ss, params.chat_id || "741845719");
  const listings = [];
  const cityFilter = String(params.city || "all").toLowerCase();

  const dealFilter = String(params.deal_type || "all").toLowerCase();
  const propFilter = String(params.property_type || "all").toLowerCase();
  const maxPriceFilter = params.max_price ? Number(params.max_price) : null;

  const perTab = [];
  tabNames.forEach(tabName => {
    if (cityFilter === "warsaw" && tabName.indexOf("Poland") === -1) return;
    if ((cityFilter === "venezia" || cityFilter === "treviso_mestre") && tabName.indexOf("Italy") === -1) return;
    const sheet = ss.getSheetByName(tabName);
    if (!sheet || sheet.getLastRow() <= 1) return;
    const tabBucket = [];
    const numRows = sheet.getLastRow() - 1;
    const numCols = Math.min(sheet.getLastColumn(), 24);
    const range = sheet.getRange(2, 1, numRows, numCols);
    const rows = range.getValues();
    const formulas = range.getFormulas();
    // Iterate newest rows first so newly scraped listings never get truncated past row 50
    for (let i = rows.length - 1; i >= 0; i--) {
      const r = rows[i];
      const f = formulas[i] || [];
      const id = String(r[0] || "").trim();
      if (!id || /^(stress_|sample_|demo_)/i.test(id)) continue;
      const st = decisions[id] || "new";
      if (!includeArchived && (st === "archived" || st === "wishlist")) continue;
      const meta = metaMap[id] || {};
      const itemDeal = String(meta.deal_type || "rent").toLowerCase();
      const itemProp = String(meta.property_type || "apartment").toLowerCase();
      const area = Number(r[8] || 0);
      const effPrice = Number(r[4] || r[3] || 0);
      if (dealFilter !== "all" && itemDeal !== dealFilter) continue;
      if (propFilter !== "all" && itemProp !== propFilter) continue;
      if (maxPriceFilter && effPrice > maxPriceFilter) continue;
      const formulaUrl = extractUrlFromHyperlinkFormula(f[1]);
      const rawTitle = String(r[1] || "").trim();
      const formulaTitle = extractTitleFromHyperlinkFormula(f[1]);
      const cleanTitle = (rawTitle && !rawTitle.startsWith("#"))
        ? rawTitle
        : String(meta.title || formulaTitle || id);
      tabBucket.push({
        id: id,
        composite_id: id,
        city: String(r[2] || (tabName.indexOf("Italy") >= 0 ? "Venezia" : "Warszawa")),
        country: tabName.indexOf("Italy") >= 0 ? "Italy" : "Poland",
        title: cleanTitle,
        suitability_score: Number(r[21] || 0),
        true_monthly_cost: Number(r[3] || effPrice || 0),
        effective_price: effPrice,
        price_pln: tabName.indexOf("Italy") === -1 ? effPrice : null,
        price_eur: tabName.indexOf("Italy") >= 0 ? effPrice : null,
        admin_fee: Number(r[5] || 0),
        area_sqm: area,
        rooms: Number(r[9] || 0),
        currency: String(r[7] || (tabName.indexOf("Italy") >= 0 ? "EUR" : "PLN")),
        center_duration_min: Number(r[10] || 0),
        transit_duration_min: Number(meta.transit_duration_min || r[12] || r[10] || 0),
        supermarket_name: String(r[13] || ""),
        supermarket_walk_min: Number(r[14] || 0),
        parks_count: Number(r[16] || 0),
        hazard_flags: String(r[17] || "None"),
        renovation_grade: String(r[18] || "Unknown"),
        pet_policy: String(r[19] || "Unknown"),
        lease_terms: String(r[20] || ""),
        ai_summary: String(r[22] || ""),
        source: String(meta.source || "sheets"),
        deal_type: itemDeal,
        property_type: itemProp,
        url: String(meta.url || formulaUrl || ""),
        photos: Array.isArray(meta.photos) ? meta.photos : [],
        scam_warnings: Array.isArray(meta.scam_warnings) ? meta.scam_warnings : [],
        price_per_sqm: meta.price_per_sqm || (area > 0 && effPrice > 0 ? Math.round(effPrice / area) : null),
        previous_price: meta.previous_price || null,
        price_drop_percent: meta.price_drop_percent || null,
        latitude: Number(meta.latitude || 0),
        longitude: Number(meta.longitude || 0),
        state: st
      });
    }
    if (tabBucket.length) perTab.push(tabBucket);
  });
  const seenListingIds = {};
  const maxLen = perTab.reduce((acc, arr) => Math.max(acc, arr.length), 0);
  for (let k = 0; k < maxLen; k++) {
    for (let t = 0; t < perTab.length; t++) {
      if (k < perTab[t].length) {
        const cand = perTab[t][k];
        const prevIdx = seenListingIds[cand.id];
        if (prevIdx !== undefined) {
          const prev = listings[prevIdx];
          const candRank = (cand.suitability_score > 0 ? 2 : 0) + (cand.center_duration_min > 0 ? 1 : 0);
          const prevRank = (prev.suitability_score > 0 ? 2 : 0) + (prev.center_duration_min > 0 ? 1 : 0);
          if (candRank > prevRank) listings[prevIdx] = cand;
        } else {
          seenListingIds[cand.id] = listings.length;
          listings.push(cand);
        }
      }
    }
  }
  return listings;
}

function getListingsResponse(params) {
  const listings = collectListingsFromSheets(params || {}, false);
  const limit = Math.max(1, Math.min(150, Number((params && params.limit) || 50)));
  const sliced = listings.slice(0, limit);
  return jsonResponse({ status: "ok", count: sliced.length, total_count: listings.length, listings: sliced });
}

function savePreferencesRecord(prefs) {
  return withScriptLock(function () {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    let sheet = ss.getSheetByName("User Preferences");
    if (!sheet) {
      sheet = ss.insertSheet("User Preferences");
      sheet.appendRow(["chat_id", "json_payload", "updated_at"]);
      sheet.getRange("A:A").setNumberFormat("@");
    }
    const cid = String(prefs.chat_id || "741845719").trim();
    const idx = findRowById(sheet, cid);
    const now = new Date().toISOString();
    const toSave = Object.assign({}, prefs, { chat_id: cid, updated_at: now, is_default: false });
    const raw = JSON.stringify(toSave);
    if (idx > 0) {
      sheet.getRange(idx, 1).setNumberFormat("@");
      sheet.getRange(idx, 1, 1, 3).setValues([[cid, raw, now]]);
    } else {
      sheet.appendRow([cid, raw, now]);
      sheet.getRange(sheet.getLastRow(), 1).setNumberFormat("@");
    }
    return toSave;
  });
}

function handleSavePreferences(payload) {
  const saved = savePreferencesRecord(payload);
  let scanTriggered = false;
  let scanMsg = "";
  try {
    const hasFilter = Boolean(
      (saved.city && String(saved.city).toLowerCase() !== "all") ||
      saved.max_price != null ||
      (Array.isArray(saved.boundary_polygon) && saved.boundary_polygon.length >= 3)
    );
    if (payload.auto_scan !== false && hasFilter) {
      const cfg = getBotConfig();
      const cid = String(saved.chat_id || "").trim();
      const isAdmin = cid && cid === cfg.adminId;
      const uState = cid ? checkOrRegisterUserInSheet(cid, "", cfg) : { status: "pending" };
      if (isAdmin || uState.status === "active") {
        const props = PropertiesService.getScriptProperties();
        const key = "LAST_SAVE_SCAN_TS_" + cid;
        const lastTs = Number(props.getProperty(key) || "0");
        const nowTs = Date.now();
        if (!lastTs || (nowTs - lastTs) >= 45000) {
          const scanRes = triggerGitHubWorkflow(saved.city || "all", cfg, {
            target_chat_id: cid,
            trigger_source: "filter_saved",
            limit: "25"
          });
          if (scanRes && scanRes.ok) {
            props.setProperty(key, String(nowTs));
            scanTriggered = true;
            scanMsg = "Автопоиск запущен";
          } else if (scanRes && scanRes.reason) {
            scanMsg = scanRes.reason;
          }
        }
      }
    }
  } catch (err) {
    scanMsg = err.toString();
  }
  return jsonResponse({
    status: "ok",
    preferences: saved,
    scan_triggered: scanTriggered,
    scan_message: scanMsg
  });
}

function getPreferencesResponse(chatId) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = ss.getSheetByName("User Preferences");
  const cid = String(chatId || "741845719").trim();
  if (sheet && sheet.getLastRow() > 1) {
    const idx = findRowById(sheet, cid);
    if (idx > 0) {
      try {
        const parsed = JSON.parse(sheet.getRange(idx, 2).getValue());
        parsed.is_default = false;
        return jsonResponse({ status: "ok", preferences: parsed });
      } catch (_) {}
    }
  }
  return jsonResponse({
    status: "ok",
    preferences: { chat_id: cid, city: "warsaw", deal_type: "rent", property_type: "apartment", max_price: 5000, currency: "PLN", is_default: true }
  });
}

function getAllPreferencesResponse() {
  const cfg = getBotConfig();
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const statusMap = {};
  const uSheet = ss.getSheetByName("Users & Access");
  if (uSheet && uSheet.getLastRow() > 1) {
    const uRows = uSheet.getRange(2, 1, uSheet.getLastRow() - 1, 5).getValues();
    uRows.forEach(r => {
      const uid = String(r[0] || "").trim();
      if (uid) statusMap[uid] = String(r[4] || "pending").trim().toLowerCase();
    });
  }
  const sheet = ss.getSheetByName("User Preferences");
  const list = [];
  if (sheet && sheet.getLastRow() > 1) {
    const rows = sheet.getRange(2, 1, sheet.getLastRow() - 1, 2).getValues();
    rows.forEach(r => {
      const cid = String(r[0] || "").trim();
      if (!cid) return;
      const st = statusMap[cid] || (cid === cfg.adminId ? "active" : "pending");
      if (st !== "active" && cid !== cfg.adminId) return;
      try {
        const parsed = JSON.parse(String(r[1] || "{}"));
        parsed.chat_id = cid;
        parsed.is_default = false;
        list.push(parsed);
      } catch (_) {}
    });
  }
  return jsonResponse({ status: "ok", count: list.length, preferences_list: list });
}

function saveDecisionRecord(chatId, listingId, state) {
  return withScriptLock(function () {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    let sheet = ss.getSheetByName("User Decisions");
    if (!sheet) {
      sheet = ss.insertSheet("User Decisions");
      sheet.appendRow(["chat_id", "listing_id", "state", "updated_at"]);
      sheet.getRange("A:A").setNumberFormat("@");
    }
    const cid = String(chatId);
    const lid = String(listingId);
    const st = String(state);
    const now = new Date().toISOString();
    if (sheet.getLastRow() > 1) {
      const rows = sheet.getRange(2, 1, sheet.getLastRow() - 1, 2).getValues();
      for (let i = 0; i < rows.length; i++) {
        if (String(rows[i][0]).trim() === cid && String(rows[i][1]).trim() === lid) {
          sheet.getRange(i + 2, 1).setNumberFormat("@");
          sheet.getRange(i + 2, 1, 1, 4).setValues([[cid, lid, st, now]]);
          return;
        }
      }
    }
    sheet.appendRow([cid, lid, st, now]);
    sheet.getRange(sheet.getLastRow(), 1).setNumberFormat("@");
  });
}

function handleSetDecision(payload) {
  saveDecisionRecord(payload.chat_id || "741845719", payload.listing_id || "", payload.state || "wishlist");
  return jsonResponse({ status: "ok", listing_id: payload.listing_id, state: payload.state });
}

function getWishlistResponse(chatId) {
  const cid = String(chatId || "741845719");
  const all = collectListingsFromSheets({ chat_id: cid }, true);
  const items = all.filter(it => it.state === "wishlist");
  return jsonResponse({ status: "ok", listings: items });
}

function handleAdminSetStatus(payload) {
  const cfg = getBotConfig();
  const caller = String(payload.admin_chat_id || payload.chat_id || "").trim();
  if (caller !== cfg.adminId) {
    return jsonResponse({ status: "error", error: "Forbidden: admin only" });
  }
  return withScriptLock(function () {
    setUserStatusInSheet(payload.target_chat_id, payload.status);
    return jsonResponse({ status: "ok", target_chat_id: payload.target_chat_id, new_status: payload.status });
  });
}

function handleTriggerScanAction(payload) {
  const cfg = getBotConfig();
  const caller = String((payload && (payload.admin_chat_id || payload.chat_id)) || "").trim();
  const isAdmin = caller && caller === cfg.adminId;
  const userState = caller ? checkOrRegisterUserInSheet(caller, "", cfg) : { status: "pending" };
  if (!isAdmin && userState.status !== "active") {
    return jsonResponse({ status: "error", error: "Forbidden: active users only" });
  }
  return withScriptLock(function () {
    const props = PropertiesService.getScriptProperties();
    const lastTs = Number(props.getProperty("LAST_SCAN_TRIGGER_TS") || "0");
    const nowTs = Date.now();
    if (!isAdmin && lastTs > 0 && (nowTs - lastTs) < 180000) {
      return jsonResponse({ status: "ok", message: "⏳ Скан уже запущен недавно — новые варианты появятся через 1–2 минуты." });
    }
    const scanCity = payload && payload.city ? payload.city : getSavedUserCity(caller);
    const res = triggerGitHubWorkflow(scanCity || "all", cfg);
    if (res.ok) {
      props.setProperty("LAST_SCAN_TRIGGER_TS", String(nowTs));
    }
    return jsonResponse({ status: res.ok ? "ok" : "error", message: res.ok ? "Скан запущен в GitHub Actions!" : res.reason });
  });
}

function scheduledCloudScan() {
  const cfg = getBotConfig();
  return triggerGitHubWorkflow("all", cfg);
}

function handleCleanupSampleRows(payload) {
  const cfg = getBotConfig();
  const caller = String((payload && (payload.admin_chat_id || payload.chat_id)) || "").trim();
  if (caller !== cfg.adminId) {
    return jsonResponse({ status: "error", error: "Forbidden: admin only" });
  }
  return withScriptLock(function () {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const testUserIds = {
      "555444333": true,
      "999888777": true,
      "12345": true,
      "100": true,
      "999888": true,
      "111222": true,
      "poly_updater": true,
      "spammer": true,
      "user_c14": true,
      "555001": true,
      "555002": true,
      "777888": true
    };
    const purgeCities = Array.isArray(payload && payload.purge_cities)
      ? payload.purge_cities.map(c => String(c || "").trim().toLowerCase()).filter(Boolean)
      : ["cavarzere", "annone veneto", "mira", "scorze", "scorzè"];
    const dropBroken = Boolean(payload && payload.drop_broken);
    let removed = 0;

    // 1. Purge test users & duplicate rows in Users & Access, User Preferences, User Decisions
    [
      { name: "Users & Access", col: 1, dedupe: true },
      { name: "User Preferences", col: 1, dedupe: true },
      { name: "User Decisions", col: 1, dedupe: false }
    ].forEach(cfgTab => {
      const sheet = ss.getSheetByName(cfgTab.name);
      if (!sheet || sheet.getLastRow() <= 1) return;
      const lastRow = sheet.getLastRow();
      const vals = sheet.getRange(2, cfgTab.col, lastRow - 1, 1).getValues();
      const seenU = {};
      for (let i = vals.length - 1; i >= 0; i--) {
        const uid = String(vals[i][0] || "").replace(/^'+/, "").trim();
        if (!uid || testUserIds[uid] || (cfgTab.dedupe && seenU[uid])) {
          sheet.deleteRow(i + 2);
          removed++;
        } else {
          seenU[uid] = true;
        }
      }
    });

    // 2. Purge sample/duplicate/broken/out-of-zone rows in listing tabs
    ["Poland (Warszawa)", "Italy (Venezia)"].forEach(tabName => {
      const sheet = ss.getSheetByName(tabName);
      if (!sheet || sheet.getLastRow() <= 1) return;
      const lastRow = sheet.getLastRow();
      const numCols = Math.min(sheet.getLastColumn(), 24);
      const rows = sheet.getRange(2, 1, lastRow - 1, numCols).getValues();
      const bestIdxById = {};
      const rowScores = rows.map(r => {
        const score = Number(r[21] || 0);
        const comm = Number(r[10] || 0);
        const reno = String(r[18] || "Unknown").trim().toLowerCase();
        return (score > 0 ? 4 : 0) + (comm > 0 ? 2 : 0) + (reno !== "unknown" ? 1 : 0);
      });
      for (let i = 0; i < rows.length; i++) {
        const id = String(rows[i][0] || "").replace(/^'+/, "").trim();
        if (!id) continue;
        if (bestIdxById[id] === undefined || rowScores[i] >= rowScores[bestIdxById[id]]) {
          bestIdxById[id] = i;
        }
      }
      for (let i = rows.length - 1; i >= 0; i--) {
        const id = String(rows[i][0] || "").replace(/^'+/, "").trim();
        const cityLow = String(rows[i][2] || "").trim().toLowerCase();
        const isSample = !id || /^(stress_|sample_|demo_)/i.test(id);
        const isDup = bestIdxById[id] !== undefined && bestIdxById[id] !== i;
        const isPurgedCity = purgeCities.some(pc => cityLow.includes(pc));
        const isBroken = dropBroken && Number(rows[i][21] || 0) === 0 && Number(rows[i][10] || 0) === 0 && String(rows[i][18] || "Unknown").toLowerCase() === "unknown";
        if (isSample || isDup || isPurgedCity || isBroken) {
          sheet.deleteRow(i + 2);
          removed++;
        }
      }
    });

    // 3. Deduplicate & purge sample/broken IDs in Listings Metadata & User Decisions (col 2)
    [
      { name: "Listings Metadata", col: 1, dedupe: true },
      { name: "User Decisions", col: 2, dedupe: false }
    ].forEach(t => {
      const sheet = ss.getSheetByName(t.name);
      if (!sheet || sheet.getLastRow() <= 1) return;
      const lastRow = sheet.getLastRow();
      const vals = sheet.getRange(2, t.col, lastRow - 1, 1).getValues();
      const seenM = {};
      for (let i = vals.length - 1; i >= 0; i--) {
        const id = String(vals[i][0] || "").replace(/^'+/, "").trim();
        if (!id || /^(stress_|sample_|demo_)/i.test(id) || (t.dedupe && seenM[id])) {
          sheet.deleteRow(i + 2);
          removed++;
        } else {
          seenM[id] = true;
        }
      }
    });
    return jsonResponse({ status: "ok", removed: removed });
  });
}

function handleWipeAllListings(payload) {
  const cfg = getBotConfig();
  const caller = String((payload && (payload.admin_chat_id || payload.chat_id)) || "").trim();
  if (caller !== cfg.adminId) {
    return jsonResponse({ status: "error", error: "Forbidden: admin only" });
  }
  return withScriptLock(function () {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const clearTabs = ["Poland (Warszawa)", "Italy (Venezia)", "Listings Metadata", "User Decisions"];
    const clearedTabs = [];
    let removedRows = 0;

    clearTabs.forEach(tabName => {
      const sheet = ss.getSheetByName(tabName);
      if (!sheet || sheet.getLastRow() <= 1) return;
      const count = sheet.getLastRow() - 1;
      sheet.deleteRows(2, count);
      removedRows += count;
      clearedTabs.push(tabName);
    });

    const testUserIds = {
      "555444333": true, "999888777": true, "12345": true, "100": true,
      "999888": true, "111222": true, "poly_updater": true, "spammer": true,
      "user_c14": true, "555001": true, "555002": true, "777888": true
    };
    ["Users & Access", "User Preferences"].forEach(tabName => {
      const sheet = ss.getSheetByName(tabName);
      if (!sheet || sheet.getLastRow() <= 1) return;
      const vals = sheet.getRange(2, 1, sheet.getLastRow() - 1, 1).getValues();
      const seen = {};
      for (let i = vals.length - 1; i >= 0; i--) {
        const uid = String(vals[i][0] || "").replace(/^'+/, "").trim();
        if (!uid || testUserIds[uid] || seen[uid]) {
          sheet.deleteRow(i + 2);
          removedRows++;
        } else {
          seen[uid] = true;
        }
      }
    });

    return jsonResponse({ status: "ok", cleared_tabs: clearedTabs, removed_rows: removedRows });
  });
}

