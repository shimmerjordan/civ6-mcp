-- Civ6 MCP Observer (Read-Only UI Telemetry Emitter)
-- Purely read-only InGame UI script: reads ONLY Game.GetLocalPlayer() and
-- tiles currently visible under PlayersVisibility[me]:IsVisible(x, y).
-- Never issues gameplay commands, never writes saves, never alters rules.

local PREFIX = "CIV6_MCP_OBS|"
local g_LastSnapshotKey = ""
local g_LastSelectionKey = ""

local function escapeJson(s)
    s = tostring(s or "")
    s = s:gsub("\\", "\\\\")
    s = s:gsub('"', '\\"')
    s = s:gsub("\n", "\\n")
    s = s:gsub("\r", "\\r")
    s = s:gsub("\t", "\\t")
    return '"' .. s .. '"'
end

local function isArray(t)
    local count = 0
    for k, _ in pairs(t) do
        if type(k) ~= "number" or k < 1 or math.floor(k) ~= k then
            return false
        end
        count = count + 1
    end
    return count == #t
end

local function encodeJson(val)
    local vt = type(val)
    if val == nil then
        return "null"
    elseif vt == "boolean" then
        return val and "true" or "false"
    elseif vt == "number" then
        if val ~= val or val == math.huge or val == -math.huge then
            return "0"
        end
        if math.floor(val) == val then
            return tostring(math.floor(val))
        end
        return string.format("%.2f", val)
    elseif vt == "string" then
        return escapeJson(val)
    elseif vt == "table" then
        local parts = {}
        if isArray(val) then
            for i = 1, #val do
                parts[#parts + 1] = encodeJson(val[i])
            end
            return "[" .. table.concat(parts, ",") .. "]"
        else
            for k, v in pairs(val) do
                parts[#parts + 1] = escapeJson(k) .. ":" .. encodeJson(v)
            end
            return "{" .. table.concat(parts, ",") .. "}"
        end
    end
    return "null"
end

local function safeNum(fn, fallback)
    local ok, v = pcall(fn)
    if ok and type(v) == "number" then
        return v
    end
    return fallback or 0
end

local function safeStr(fn, fallback)
    local ok, v = pcall(fn)
    if ok and v ~= nil then
        return tostring(v)
    end
    return fallback or ""
end

local function collectBlockers(me)
    local out = {}
    local seen = {}
    pcall(function()
        local list = NotificationManager.GetList(me)
        if not list then return end
        for _, nid in ipairs(list) do
            local entry = NotificationManager.Find(me, nid)
            if entry and not entry:IsDismissed() then
                local bt = entry:GetEndTurnBlocking()
                if bt and bt ~= 0 then
                    local name = "BLOCKER_" .. tostring(bt)
                    for k, v in pairs(EndTurnBlockingTypes) do
                        if v == bt then
                            name = k
                            break
                        end
                    end
                    if not seen[name] then
                        seen[name] = true
                        out[#out + 1] = name
                    end
                end
            end
        end
    end)
    return out
end

local function emitSnapshot(eventName)
    local me = Game.GetLocalPlayer()
    if me == nil or me < 0 then
        return
    end
    local pPlayer = Players[me]
    if not pPlayer then
        return
    end

    local turn = safeNum(function() return Game.GetCurrentGameTurn() end, 0)
    local isTurnActive = false
    pcall(function() isTurnActive = pPlayer:IsTurnActive() end)

    local dedupKey = tostring(turn) .. "|" .. tostring(eventName) .. "|" .. tostring(isTurnActive)
    if eventName == "TurnBegin" and dedupKey == g_LastSnapshotKey then
        return
    end
    g_LastSnapshotKey = dedupKey

    local isMP, isLAN, isInternet, isHost = false, false, false, false
    pcall(function() isMP = GameConfiguration.IsAnyMultiplayer() end)
    pcall(function() isLAN = GameConfiguration.IsLANMultiplayer() end)
    pcall(function() isInternet = GameConfiguration.IsInternetMultiplayer() end)
    pcall(function() isHost = Network.IsHost() end)

    local civType, leaderType = "", ""
    pcall(function()
        local pc = PlayerConfigurations[me]
        if pc then
            civType = pc:GetCivilizationTypeName() or ""
            leaderType = pc:GetLeaderTypeName() or ""
        end
    end)

    -- Yields & treasury
    local yields = {
        science = safeNum(function() return pPlayer:GetTechs():GetScienceYield() end, 0),
        culture = safeNum(function() return pPlayer:GetCulture():GetCultureYield() end, 0),
        gold_balance = math.floor(safeNum(function() return pPlayer:GetTreasury():GetGoldBalance() end, 0)),
        gold_net = safeNum(function() return pPlayer:GetTreasury():GetGoldYield() - pPlayer:GetTreasury():GetTotalMaintenance() end, 0),
        faith_balance = math.floor(safeNum(function() return pPlayer:GetReligion():GetFaithBalance() end, 0)),
        faith = safeNum(function() return pPlayer:GetReligion():GetFaithYield() end, 0),
        favor = math.floor(safeNum(function() return pPlayer:GetFavor() end, 0)),
    }

    -- Current research & civic
    local research = { tech = "None", tech_turns = -1, civic = "None", civic_turns = -1 }
    pcall(function()
        local techs = pPlayer:GetTechs()
        local tid = techs:GetResearchingTech()
        if tid and tid >= 0 and GameInfo.Technologies[tid] then
            research.tech = GameInfo.Technologies[tid].TechnologyType
            research.tech_turns = techs:GetTurnsLeft()
        end
    end)
    pcall(function()
        local cul = pPlayer:GetCulture()
        local cid = cul:GetProgressingCivic()
        if cid and cid >= 0 and GameInfo.Civics[cid] then
            research.civic = GameInfo.Civics[cid].CivicType
            research.civic_turns = cul:GetTurnsLeft()
        end
    end)

    -- Local player's cities
    local cities = {}
    local anchorPoints = {}
    pcall(function()
        local pCities = pPlayer:GetCities()
        if not pCities then return end
        for _, city in pCities:Members() do
            local cx, cy = city:GetX(), city:GetY()
            anchorPoints[#anchorPoints + 1] = { cx, cy }
            local bq = city:GetBuildQueue()
            local producing = "None"
            local prodTurns = -1
            pcall(function()
                local hash = bq:GetCurrentProductionTypeHash()
                if hash and hash ~= 0 then
                    local info = GameInfo.Units[hash] or GameInfo.Buildings[hash] or GameInfo.Districts[hash] or GameInfo.Projects[hash]
                    if info then
                        producing = info.UnitType or info.BuildingType or info.DistrictType or info.ProjectType or producing
                    end
                    prodTurns = bq:GetTurnsLeft()
                end
            end)
            local growth = city:GetGrowth()
            cities[#cities + 1] = {
                name = safeStr(function() return Locale.Lookup(city:GetName()) end, "City"),
                pop = safeNum(function() return city:GetPopulation() end, 0),
                x = cx,
                y = cy,
                producing = producing,
                prod_turns = prodTurns,
                food = safeNum(function() return city:GetYield(YieldTypes.FOOD) end, 0),
                prod = safeNum(function() return city:GetYield(YieldTypes.PRODUCTION) end, 0),
                sci = safeNum(function() return city:GetYield(YieldTypes.SCIENCE) end, 0),
                cul = safeNum(function() return city:GetYield(YieldTypes.CULTURE) end, 0),
                housing = safeNum(function() return growth:GetHousing() end, 0),
                amenities = safeNum(function() return growth:GetAmenities() - growth:GetAmenitiesNeeded() end, 0),
            }
        end
    end)

    -- Local player's units
    local units = {}
    pcall(function()
        local pUnits = pPlayer:GetUnits()
        if not pUnits then return end
        for _, unit in pUnits:Members() do
            local ux, uy = unit:GetX(), unit:GetY()
            local info = GameInfo.Units[unit:GetType()]
            local u = {
                type = info and info.UnitType or tostring(unit:GetType()),
                x = ux,
                y = uy,
                hp = 100 - safeNum(function() return unit:GetDamage() end, 0),
                moves = safeNum(function() return unit:GetMovesRemaining() end, 0),
                max_moves = safeNum(function() return unit:GetMaxMoves() end, 0),
            }
            local charges = safeNum(function() return unit:GetBuildCharges() end, 0)
            if charges > 0 then
                u.charges = charges
            end
            units[#units + 1] = u
        end
    end)

    -- Fog-of-war-safe visible foreign combat units near your cities
    local threats = {}
    pcall(function()
        local vis = PlayersVisibility[me]
        if not vis then return end
        local allPlayers = PlayerManager.GetAlive()
        for _, other in ipairs(allPlayers) do
            local oid = other:GetID()
            if oid ~= me then
                local ownerCiv = ""
                pcall(function()
                    local opc = PlayerConfigurations[oid]
                    if opc then ownerCiv = opc:GetCivilizationTypeName() or tostring(oid) end
                end)
                local oUnits = other:GetUnits()
                if oUnits then
                    for _, ou in oUnits:Members() do
                        if #threats >= 25 then break end
                        local ux, uy = ou:GetX(), ou:GetY()
                        if vis:IsVisible(ux, uy) then
                            local info = GameInfo.Units[ou:GetType()]
                            local combat = info and (info.Combat or 0) or 0
                            local ranged = info and (info.RangedCombat or 0) or 0
                            if combat > 0 or ranged > 0 then
                                local near = (#anchorPoints == 0)
                                for _, ap in ipairs(anchorPoints) do
                                    if Map.GetPlotDistance(ux, uy, ap[1], ap[2]) <= 10 then
                                        near = true
                                        break
                                    end
                                end
                                if near then
                                    threats[#threats + 1] = {
                                        owner = ownerCiv,
                                        type = info and info.UnitType or tostring(ou:GetType()),
                                        x = ux,
                                        y = uy,
                                        hp = 100 - safeNum(function() return ou:GetDamage() end, 0),
                                    }
                                end
                            end
                        end
                    end
                end
            end
        end
    end)

    local payload = {
        kind = "snapshot",
        event = eventName,
        turn = turn,
        player_id = me,
        civ = civType,
        leader = leaderType,
        is_multiplayer = isMP,
        is_lan = isLAN,
        is_internet = isInternet,
        is_host = isHost,
        is_turn_active = isTurnActive,
        yields = yields,
        research = research,
        cities = cities,
        units = units,
        visible_threats = threats,
        blockers = collectBlockers(me),
    }

    print(PREFIX .. encodeJson(payload))
end

local function onUnitSelectionChanged(playerID, unitID, hexI, hexJ, hexK, bSelected, bEditable)
    if not bSelected then return end
    local me = Game.GetLocalPlayer()
    if playerID ~= me then return end
    local key = "U|" .. tostring(unitID) .. "|" .. tostring(hexI) .. "|" .. tostring(hexJ)
    if key == g_LastSelectionKey then return end
    g_LastSelectionKey = key
    pcall(function()
        local unit = Players[me]:GetUnits():FindID(unitID)
        if not unit then return end
        local info = GameInfo.Units[unit:GetType()]
        local payload = {
            kind = "selection",
            selection_type = "unit",
            turn = safeNum(function() return Game.GetCurrentGameTurn() end, 0),
            unit_type = info and info.UnitType or tostring(unit:GetType()),
            x = unit:GetX(),
            y = unit:GetY(),
            hp = 100 - safeNum(function() return unit:GetDamage() end, 0),
            moves = safeNum(function() return unit:GetMovesRemaining() end, 0),
            summary = (info and info.UnitType or "Unit") .. " at (" .. tostring(unit:GetX()) .. "," .. tostring(unit:GetY()) .. ")",
        }
        print(PREFIX .. encodeJson(payload))
    end)
end

local function onCitySelectionChanged(playerID, cityID, i, j, k, isSelected, isEditable)
    if not isSelected then return end
    local me = Game.GetLocalPlayer()
    if playerID ~= me then return end
    local key = "C|" .. tostring(cityID)
    if key == g_LastSelectionKey then return end
    g_LastSelectionKey = key
    pcall(function()
        local city = Players[me]:GetCities():FindID(cityID)
        if not city then return end
        local name = safeStr(function() return Locale.Lookup(city:GetName()) end, "City")
        local payload = {
            kind = "selection",
            selection_type = "city",
            turn = safeNum(function() return Game.GetCurrentGameTurn() end, 0),
            city_name = name,
            pop = safeNum(function() return city:GetPopulation() end, 0),
            x = city:GetX(),
            y = city:GetY(),
            summary = name .. " (pop " .. tostring(safeNum(function() return city:GetPopulation() end, 0)) .. ")",
        }
        print(PREFIX .. encodeJson(payload))
    end)
end

local function Initialize()
    Events.LocalPlayerTurnBegin.Add(function() pcall(emitSnapshot, "LocalPlayerTurnBegin") end)
    Events.LocalPlayerTurnEnd.Add(function() pcall(emitSnapshot, "LocalPlayerTurnEnd") end)
    Events.TurnBegin.Add(function() pcall(emitSnapshot, "TurnBegin") end)
    Events.LoadGameViewStateDone.Add(function() pcall(emitSnapshot, "LoadGameViewStateDone") end)
    Events.UnitSelectionChanged.Add(onUnitSelectionChanged)
    Events.CitySelectionChanged.Add(onCitySelectionChanged)
    pcall(emitSnapshot, "Initialized")
end

Initialize()
